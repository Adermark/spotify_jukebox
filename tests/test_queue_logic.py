from app.queue_logic import order_queue


def item(id, user, t, priority=0):
    return {"id": id, "user_id": user, "added_at": t, "priority": priority}


def ids(items):
    return [i["id"] for i in items]


def test_plain_fifo():
    items = [item(1, "a", 1), item(2, "a", 2), item(3, "b", 3)]
    assert ids(order_queue(items, fair_rotation=False, allow_consecutive=True)) == [1, 2, 3]


def test_fair_rotation_round_robin():
    # A adds three songs, then B and C add one each: B and C jump ahead of A's 2nd and 3rd.
    items = [item(1, "a", 1), item(2, "a", 2), item(3, "a", 3), item(4, "b", 4), item(5, "c", 5)]
    assert ids(order_queue(items, fair_rotation=True, allow_consecutive=True)) == [1, 4, 5, 2, 3]


def test_no_consecutive_spreads_users():
    items = [item(1, "a", 1), item(2, "a", 2), item(3, "b", 3), item(4, "b", 4)]
    assert ids(order_queue(items, fair_rotation=False, allow_consecutive=False)) == [1, 3, 2, 4]


def test_no_consecutive_respects_last_played_user():
    items = [item(1, "a", 1), item(2, "b", 2)]
    assert ids(order_queue(items, fair_rotation=False, allow_consecutive=False, last_user_id="a")) == [2, 1]


def test_no_consecutive_falls_back_when_unavoidable():
    items = [item(1, "a", 1), item(2, "a", 2)]
    assert ids(order_queue(items, fair_rotation=False, allow_consecutive=False)) == [1, 2]


def test_pinned_items_go_first():
    items = [item(1, "a", 1), item(2, "b", 2), item(3, "c", 3, priority=1), item(4, "d", 4, priority=2)]
    assert ids(order_queue(items, fair_rotation=True, allow_consecutive=True)) == [4, 3, 1, 2]


def play_out(items, until=10_000, **rules):
    """Play songs one at a time like the jukebox does, working out the order again each time."""
    left, turns, last, out, now = list(items), {}, None, [], 100
    while left and now < until:
        here = [i for i in left if i["added_at"] <= now]
        nxt = order_queue(here, last_user_id=last, last_turns=turns, **rules)[0]
        left.remove(nxt)
        last = nxt["user_id"]
        turns[last] = now
        out.append(nxt["id"])
        now += 10
    return out


FAIR = {"fair_rotation": True, "allow_consecutive": False}


def test_your_next_song_doesnt_become_a_first_song_once_one_has_played():
    # Johanna and Cissi added many songs early, Camilla and Andreas one each a little later.
    items = ([item(n, "johanna", n) for n in range(1, 7)] + [item(n, "cissi", n) for n in range(11, 17)]
             + [item(21, "camilla", 21), item(22, "andreas", 22)])
    assert play_out(items, **FAIR)[:8] == [1, 11, 21, 22, 2, 12, 3, 13]


def test_the_order_shown_is_the_order_played():
    items = [item(n, "abcd"[n * n % 7 % 4], n) for n in range(1, 30)]
    for consecutive in (True, False):
        rules = {"fair_rotation": True, "allow_consecutive": consecutive}
        assert play_out(items, **rules) == ids(order_queue(items, **rules))


def test_joining_the_line_when_adding_a_song():
    items = [item(1, "a", 1), item(2, "b", 50), item(3, "c", 70)]
    turns = {"a": 60, "b": 10}  # a just had a turn; b's was before b added this song; c is new
    assert ids(order_queue(items, last_turns=turns, **FAIR)) == [2, 1, 3]
    # The last one played still waits if someone else has a song.
    assert ids(order_queue([items[0], items[2]], last_turns=turns, last_user_id="a", **FAIR)) == [3, 1]


def test_a_pinned_song_is_a_turn():
    items = [item(1, "a", 1), item(2, "a", 2, priority=1), item(3, "b", 3)]
    assert ids(order_queue(items, last_turns={}, **FAIR)) == [2, 3, 1]
