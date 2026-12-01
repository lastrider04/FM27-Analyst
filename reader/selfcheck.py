"""Reader self-check: is the offset profile still right for the running game build?

Run when the game starts. A patch usually changes game_plugin.dll, so the build has no profile (UnknownBuild). Small
patches often leave the data where it was, so for an unknown build each known profile is tried: if one passes every
check against the user's own squad, it's adopted for that build (see profile.adopt) and captures carry on. If none
passes, or a known build's values look wrong, captures are paused until the reader is recalibrated.
"""
from __future__ import annotations

import datetime as dt
import time

from .process import GameProcess
from .profile import UnknownBuild, adopt, known_builds, load_profile, load_profile_file

MIN_PLAYERS = 11

# Each profile vtable and the class FM27 names it with (MSVC RTTI), and its base offset. A patch can move one class
# but not another: the 1 Dec 2026 patch moved results and competitions, so the squad still read fine while every
# past fixture and match silently vanished. Checking the names catches that, even on a new save with no results yet.
EXPECTED_CLASSES = {
    "squad_player": (".?AVMATCH_PLAYER@simatch@@", 0),
    "person": (".?AVACTUAL_PLAYER@db@@", 648),
    "club": (".?AVTEAM@db@@", 0),
    "fixture": (".?AVBASIC_SCORELINE@SCORELINE@db@@", 0),
    "scheduled_fixture": (".?AVFIXTURE@sicomps@@", 0),
    "competition": (".?AVFIXTURE_NAME@db@@", 0),
    "match_stats": (".?AVGAME_MATCH_PLAYER_STATS@@", 0),
}


def _wrong_classes(proc: GameProcess, profile: dict) -> list[str] | None:
    """Profile vtables that aren't the class they should be, read from the running game's RTTI.
    None for profiles of games these names weren't checked on (FM26), so the check is skipped there."""
    from .memory import Memory
    if "FM27" not in str(profile.get("game_version", "")):
        return None
    try:
        base = proc.module(profile["module"]).base
    except Exception:       # noqa: BLE001 - attach problems show up in the other checks
        return None
    mem, bad = Memory(proc), []
    for key, (want, want_off) in EXPECTED_CLASSES.items():
        rva = (profile.get(key) or {}).get("vtable_rva")
        if rva is None:
            continue
        rva = int(rva, 0) if isinstance(rva, str) else int(rva)
        col = mem.ptr(base + rva - 8)
        name = off = None
        if col and mem.u32(col) == 1:
            off, td = mem.u32(col + 4), mem.u32(col + 12)
            name = mem.utf8(base + td + 16, 120) if td else None
        if name != want or off != want_off:
            bad.append(f"{key} is {name or 'not a class'}" + (f" (base offset {off})" if name == want else ""))
    return bad


def self_check(proc: GameProcess, club_id: int | None) -> dict:
    """{status: ok | unknown_build | failed, build_id, checks: [{name, ok, detail}], seconds}"""
    t0 = time.time()
    build = proc.build_id()
    try:
        profile = load_profile(build)
    except UnknownBuild as e:
        return _try_known_profiles(proc, club_id, build, str(e), t0)
    detail = profile.get("game_version", build)
    if profile.get("adopted_from"):
        detail += f" (offsets from build {profile['adopted_from']})"
    return _run_checks(proc, club_id, profile, build, [{"name": "game build recognised", "ok": True, "detail": detail}], t0)


def _try_known_profiles(proc: GameProcess, club_id: int | None, build: str, why: str, t0: float) -> dict:
    """A new build: adopt the first known profile that passes every check (a full squad check needs the club)."""
    unknown = {"status": "unknown_build", "build_id": build, "seconds": 0.0,
               "checks": [{"name": "game build recognised", "ok": False, "detail": why}]}
    candidates = known_builds()
    if club_id is None or not candidates:
        unknown["seconds"] = round(time.time() - t0, 1)
        return unknown
    for src in candidates:
        r = _run_checks(proc, club_id, load_profile_file(src), build, [], t0)
        if r["status"] == "ok":
            adopt(build, src)
            r["checks"].insert(0, {"name": "game build recognised", "ok": True,
                                   "detail": f"new build {build}: the offsets from build {src} still match, so they're used"})
            return r
    unknown["checks"][0]["detail"] = (f"{why} None of the known profiles ({', '.join(candidates)}) matches this build's data "
                                      "yet - if the save is still loading, this is checked again shortly.")
    unknown["adoption_tried"] = True      # lets the app retry while a save loads, like a failed check
    unknown["seconds"] = round(time.time() - t0, 1)
    return unknown


def _run_checks(proc: GameProcess, club_id: int | None, profile: dict, build: str, checks: list[dict], t0: float) -> dict:
    def add(name, ok, detail=""):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        return ok

    bad = _wrong_classes(proc, profile)
    if bad is not None:
        add("class addresses match", not bad, "; ".join(bad) if bad else f"{len(EXPECTED_CLASSES)} classes found by name")

    from .matches import game_date
    try:
        d = game_date(proc, profile)
    except Exception as e:      # noqa: BLE001 - any read error is a failed check
        d, err = None, str(e)
    else:
        err = ""
    add("game date readable", d is not None and 1990 <= d.year <= 2100, d.isoformat() if d else err or "unreadable")

    from .fixtures import read_club_names
    try:
        names = read_club_names(proc, profile)
    except Exception as e:      # noqa: BLE001
        names, err = {}, str(e)
    add("club names readable", len(names) > 500 and (club_id is None or club_id in names),
        (f"{len(names)} clubs" + (f"; your club: {names.get(club_id, 'not found')}" if club_id is not None else ""))
        if names else err)

    if club_id is not None:     # no club chosen yet: the squad check waits until one is
        from .people import read_club_players
        try:
            players = read_club_players(proc, club_id, profile)
        except Exception as e:      # noqa: BLE001
            players, err = [], str(e)
        else:
            err = ""
        named = sum(1 for p in players if p.name)
        sane = sum(1 for p in players if p.fitness is not None and 0 <= p.fitness <= 100 and 1 <= p.ca <= 200)
        ok = len(players) >= MIN_PLAYERS and named >= 0.9 * len(players) and sane >= 0.9 * len(players)
        add("squad readable", ok, f"{len(players)} players, {named} named, {sane} with sane CA/condition" if players else err or "no players")

    status = "ok" if all(c["ok"] for c in checks) else "failed"
    return {"status": status, "build_id": build, "game_date": d.isoformat() if d else None, "checks": checks,
            "seconds": round(time.time() - t0, 1), "checked_at": dt.datetime.now().isoformat(sep=" ", timespec="seconds")}
