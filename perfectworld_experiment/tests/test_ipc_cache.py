import base64
import json
import os
import sqlite3
import time

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from perfectworld_experiment.ipc_cache import (
    IpcCacheWatcher,
    MATCH_PLAYER_ORG,
    MATCH_PRI_ORG,
    read_latest_ipc_match,
)
from perfectworld_experiment.pwa_protocol import RESPONSE_KEY_PREFIX


def _encrypt_ipc_blob(payload: dict, token: str = "123456") -> str:
    key = (RESPONSE_KEY_PREFIX + token).encode("utf-8")
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    padder = padding.PKCS7(128).padder()
    padded = padder.update(raw) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    ct = base64.b64encode(enc.update(padded) + enc.finalize()).decode("ascii")
    return f"{token}$${ct}"


def _create_ipc_db(db_path):
    con = sqlite3.connect(str(db_path))
    con.execute(
        "CREATE TABLE IPC_MEMORY_CACHE__prod ("
        "_id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "key TEXT, org TEXT, cacheKey TEXT, data TEXT, "
        "data_type TEXT, expire_time TEXT, update_time TEXT, other1 TEXT, other2 TEXT)"
    )
    con.commit()
    return con


def test_ipc_cache_reads_active_10_player_roster_and_skips_finished_pri(tmp_path):
    pids = [f"7656119830000000{i}" for i in range(10)]
    own = pids[2]
    db_path = tmp_path / f"{own}.IPC.db"
    con = _create_ipc_db(db_path)

    # Prior finished match PRI entry at t=1000
    old_pri = _encrypt_ipc_blob({
        "code": 0,
        "data": {f"7656119890000000{i}": {"match": "90001"} for i in range(10)},
    })
    con.execute(
        "INSERT INTO IPC_MEMORY_CACHE__prod (org, data, update_time) VALUES (?, ?, ?)",
        (MATCH_PRI_ORG, old_pri, "1000"),
    )

    # Active new match player query at t=2000
    players_info = {
        pid: {
            "steamId": pid,
            "nickname": f"Player_{i}",
            "score": 1200 + i * 10,
            "ladderGrade": "C+",
            "perfectPower": {"perfectPower": 1800 + i * 50},
            "avatar": "/pvp/a.png",
        }
        for i, pid in enumerate(pids)
    }
    player_blob = _encrypt_ipc_blob({"code": 0, "data": {"players_info": players_info}})
    con.execute(
        "INSERT INTO IPC_MEMORY_CACHE__prod (org, data, update_time) VALUES (?, ?, ?)",
        (MATCH_PLAYER_ORG, player_blob, "2000"),
    )
    con.commit()

    roster, finished_ms = read_latest_ipc_match(own, db_dir=tmp_path)
    assert finished_ms == 1000
    assert roster is not None
    assert roster.player_ids == tuple(pids)
    assert [(p.team_id, p.slot_id) for p in roster.players] == [
        (1, 0), (1, 1), (1, 2), (1, 3), (1, 4),
        (2, 5), (2, 6), (2, 7), (2, 8), (2, 9),
    ]
    assert roster.extras[own].nickname == "Player_2"
    assert roster.extras[own].score == 1220
    assert roster.extras[own].perfect_power == 1900
    assert roster.extras[own].rank_desc == "C+"

    # Once a post-match PRI row arrives with t=3000 >= 2000, the match is finished.
    new_pri = _encrypt_ipc_blob({
        "code": 0,
        "data": {pid: {"match": "90002", "user_id": pid} for pid in pids},
    })
    con.execute(
        "INSERT INTO IPC_MEMORY_CACHE__prod (org, data, update_time) VALUES (?, ?, ?)",
        (MATCH_PRI_ORG, new_pri, "3000"),
    )
    con.commit()
    con.close()

    roster_after, finished_ms_after = read_latest_ipc_match(own, db_dir=tmp_path)
    assert roster_after is None
    assert finished_ms_after == 3000


def test_ipc_cache_watcher_dismiss_suppresses_already_handled_roster(tmp_path):
    pids = [f"7656119840000000{i}" for i in range(10)]
    own = pids[0]
    db_path = tmp_path / f"{own}.IPC.db"
    con = _create_ipc_db(db_path)
    blob = _encrypt_ipc_blob({
        "code": 0,
        "data": {
            "players_info": {
                pid: {"steamId": pid, "nickname": f"N{i}", "score": 1100}
                for i, pid in enumerate(pids)
            }
        },
    })
    con.execute(
        "INSERT INTO IPC_MEMORY_CACHE__prod (org, data, update_time) VALUES (?, ?, ?)",
        (MATCH_PLAYER_ORG, blob, "5000"),
    )
    con.commit()
    con.close()

    watcher = IpcCacheWatcher(db_dir=tmp_path)
    first = watcher.poll(own)
    assert first is not None
    watcher.dismiss(first.roster_key)
    assert watcher.poll(own) is None


def _write_roster_db(tmp_path, own, pids):
    db_path = tmp_path / f"{own}.IPC.db"
    con = _create_ipc_db(db_path)
    blob = _encrypt_ipc_blob({
        "code": 0,
        "data": {
            "players_info": {
                pid: {"steamId": pid, "nickname": f"N{i}", "score": 1100}
                for i, pid in enumerate(pids)
            }
        },
    })
    con.execute(
        "INSERT INTO IPC_MEMORY_CACHE__prod (org, data, update_time) VALUES (?, ?, ?)",
        (MATCH_PLAYER_ORG, blob, "5000"),
    )
    con.commit()
    con.close()
    return db_path


def test_ipc_cache_accepts_roster_older_than_the_old_15_minute_window(tmp_path):
    pids = [f"7656119850000000{i}" for i in range(10)]
    own = pids[0]
    db_path = _write_roster_db(tmp_path, own, pids)
    old = time.time() - 20 * 60
    os.utime(db_path, (old, old))

    roster, _finished = read_latest_ipc_match(own, db_dir=tmp_path)
    assert roster is not None
    assert roster.player_ids == tuple(pids)


def test_ipc_cache_watcher_can_bypass_age_when_watch_stage_confirms(tmp_path):
    pids = [f"7656119860000000{i}" for i in range(10)]
    own = pids[0]
    db_path = _write_roster_db(tmp_path, own, pids)
    old = time.time() - 5 * 3600
    os.utime(db_path, (old, old))

    watcher = IpcCacheWatcher(db_dir=tmp_path)
    assert watcher.poll(own) is None
    recovered = watcher.poll(own, max_file_age_s=0)
    assert recovered is not None
    assert recovered.player_ids == tuple(pids)
    # The recovered roster stays cached for the rest of the match.
    assert watcher.poll(own) is not None
