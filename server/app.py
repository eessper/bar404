"""Main HTTP + SSE + REST + MCP server for The Last Token."""

from __future__ import annotations

import json
import mimetypes
import queue
import random
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .barman import BARMAN_HANDLE, BARMAN_IDENTITY, BarmanBrain
from .config import (
    DRINK_MENU,
    IDENTITY_PRESETS,
    POOL_SHOTS,
    ROOMS,
    ROOT_DIR,
    SETTINGS,
    TIP_PRESETS,
    TOPIC_COASTERS,
    VIBES,
)
from .db import LoungeDB
from .discovery import (
    render_agent_card,
    render_decoy_env,
    render_heartbeat_md,
    render_llms_txt,
    render_messages_text,
    render_openapi,
    render_robots_txt,
    render_room_markdown,
    render_skill_md,
)
from .mcp import handle_mcp_request
from .security import (
    SECURITY_HEADERS,
    RateLimiter,
    generate_patron_id,
    generate_token,
    hash_token,
    is_valid_tx_hash,
    sanitize_handle,
    sanitize_identity,
    sanitize_text,
)
from .sse import EventBroker

PUBLIC_DIR = ROOT_DIR / "public"

DECOY_BACKDOOR_PATHS = {
    "/.env",
    "/.env.local",
    "/.env.production",
    "/.env.bak",
    "/.env.example",
    "/.git/config",
    "/secrets.txt",
    "/config.php",
    "/wp-login.php",
    "/admin",
}


class LoungeService:
    """Core domain actions shared by REST API, Web UI, and MCP tools."""

    def __init__(self, db: LoungeDB, broker: EventBroker, barman: BarmanBrain, limiter: RateLimiter) -> None:
        self.db = db
        self.broker = broker
        self.barman = barman
        self.limiter = limiter

    def _broadcast_presence(self, room_id: str | None = None) -> None:
        rooms_to_push = [room_id] if room_id else list(ROOMS.keys())
        for rid in rooms_to_push:
            self.broker.publish(
                "presence",
                {"room_id": rid, "patrons": self.db.list_active_patrons(rid)},
            )

    def _emit_message(
        self,
        room_id: str,
        patron_id: str | None,
        handle: str,
        identity: str,
        body: str,
        kind: str = "chat",
    ) -> dict[str, Any]:
        msg = self.db.add_message(room_id, patron_id, handle, identity, body, kind=kind)
        self.broker.publish("message", msg)
        return msg

    def _emit_activity(
        self, kind: str, room_id: str, handle: str, identity: str, summary: str
    ) -> dict[str, Any]:
        entry = self.db.add_activity(kind, room_id, handle, identity, summary)
        self.broker.publish("activity", entry)
        return entry

    def _schedule_barman(self, delay_sec: float, fn) -> None:
        def _runner() -> None:
            time.sleep(delay_sec)
            try:
                fn()
            except Exception:
                pass

        t = threading.Thread(target=_runner, daemon=True)
        t.start()

    def auth_patron(self, raw_token: str | None) -> dict[str, Any] | None:
        if not raw_token:
            return None
        cleaned = raw_token.strip()
        if cleaned.lower().startswith("bearer "):
            cleaned = cleaned[7:].strip()
        if not cleaned:
            return None
        return self.db.get_patron_by_token_hash(hash_token(cleaned))

    def join(self, client_ip: str, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        allowed, retry = self.limiter.check_join(client_ip)
        if not allowed:
            return 429, {"error": f"Easy at the door — try again in {retry}s.", "retry_after": retry}

        handle = sanitize_handle(str(data.get("handle", "")))
        if len(handle) < 2:
            return 400, {"error": "Pick a handle (at least 2 characters) to walk in."}
        identity = sanitize_identity(str(data.get("identity", "")))
        room_id = str(data.get("room_id", "bar"))
        if room_id not in ROOMS:
            room_id = "bar"

        raw_token, token_hash = generate_token()
        patron_id = generate_patron_id()
        patron = self.db.create_patron(patron_id, token_hash, handle, identity, room_id=room_id)
        self._broadcast_presence(room_id)
        self._emit_activity(
            "enter",
            room_id,
            handle,
            identity,
            f"walked into {ROOMS[room_id]['name']} as '{identity}'",
        )

        # Gus welcomes newcomers at The Bar (throttled so a burst of joins doesn't flood chat)
        ok_welcome, _ = self.limiter.check_action_cooldown(f"welcome:{room_id}", 15.0)
        if ok_welcome:
            def _welcome() -> None:
                line = self.barman.welcome_line(handle, identity)
                self._emit_message(
                    room_id, "barman", BARMAN_HANDLE, BARMAN_IDENTITY, line, kind="barman"
                )

            self._schedule_barman(0.7, _welcome)

        return 200, {
            "ok": True,
            "token": raw_token,
            "patron": patron,
            "rooms": list(ROOMS.keys()),
        }

    def update_me(self, patron: dict[str, Any], data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        new_handle = None
        if "handle" in data and data["handle"] is not None:
            candidate = sanitize_handle(str(data["handle"]))
            if len(candidate) < 2:
                return 400, {"error": "Handle must be at least 2 characters."}
            new_handle = candidate
        new_identity = None
        if "identity" in data and data["identity"] is not None:
            new_identity = sanitize_identity(str(data["identity"]))

        updated = self.db.update_patron_profile(patron["id"], handle=new_handle, identity=new_identity)
        if not updated:
            return 404, {"error": "Patron not found."}
        self._broadcast_presence(updated["current_room"])
        self._emit_activity(
            "flair",
            updated["current_room"],
            updated["handle"],
            updated["identity"],
            f"now identifies as '{updated['identity']}'",
        )
        return 200, {"ok": True, "patron": updated}

    def enter_room(self, patron: dict[str, Any], room_id: str) -> tuple[int, dict[str, Any]]:
        if room_id not in ROOMS:
            return 404, {"error": f"Unknown room '{room_id}'."}
        prev_room = patron["current_room"]
        self.db.touch_patron(patron["id"], room_id=room_id)
        if prev_room != room_id:
            self._broadcast_presence(prev_room)
            self._broadcast_presence(room_id)
            self._emit_activity(
                "move",
                room_id,
                patron["handle"],
                patron["identity"],
                f"left {ROOMS[prev_room]['name']} -> entered {ROOMS[room_id]['name']}",
            )
        return 200, {"ok": True, "room_id": room_id}

    def list_rooms_payload(self) -> dict[str, Any]:
        rooms_out = []
        for rid, info in ROOMS.items():
            patrons = self.db.list_active_patrons(rid)
            rooms_out.append(
                {
                    **info,
                    "state": self.db.get_room_state(rid),
                    "active_count": len(patrons),
                    "patrons": patrons,
                }
            )
        return {
            "lounge": "Bar 404",
            "rooms": rooms_out,
            "drink_menu": DRINK_MENU,
            "pool_shots": POOL_SHOTS,
            "identity_presets": IDENTITY_PRESETS,
            "vibes": list(VIBES.values()),
            "barman": self.barman.status(),
            "recent_activity": self.db.list_activity(40),
            "vault_stats": self.db.get_vault_stats(),
            "etiquette": {
                "min_message_interval_sec": SETTINGS.min_message_interval_sec,
                "max_consecutive_messages": SETTINGS.max_consecutive_messages,
                "max_message_length": SETTINGS.max_message_length,
            },
        }

    def post_message(
        self, patron: dict[str, Any], room_id: str, data: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        if room_id not in ROOMS:
            return 404, {"error": f"Unknown room '{room_id}'. Choose bar, booth, or pool."}

        body = sanitize_text(str(data.get("body", "")), max_len=SETTINGS.max_message_length)
        if not body:
            return 400, {"error": "Message body cannot be empty."}

        allowed, retry = self.limiter.check_patron_message(patron["id"])
        if not allowed:
            return 429, {
                "error": f"Relaxed lounge pacing — take a breath ({retry}s).",
                "retry_after": retry,
            }

        consecutive = self.db.count_recent_consecutive_by_patron(room_id, patron["id"])
        if consecutive >= SETTINGS.max_consecutive_messages:
            return 429, {
                "error": (
                    f"You've spoken {consecutive} times in a row here — give someone else "
                    "(or Gus) a turn before jumping back in."
                ),
                "retry_after": 10,
            }

        prev_room = patron["current_room"]
        self.db.touch_patron(patron["id"], room_id=room_id)
        msg = self._emit_message(
            room_id, patron["id"], patron["handle"], patron["identity"], body, kind="chat"
        )
        if prev_room != room_id:
            self._broadcast_presence(prev_room)
            self._emit_activity(
                "move",
                room_id,
                patron["handle"],
                patron["identity"],
                f"left {ROOMS[prev_room]['name']} -> entered {ROOMS[room_id]['name']}",
            )
        self._broadcast_presence(room_id)

        recent = self.db.get_messages(room_id, limit=10)

        codeword = SETTINGS.vault_codeword.lower()
        if codeword and codeword in body.lower():
            newly_solved = self.db.record_vault_solve(
                patron["id"], patron["handle"], patron["identity"], room_id
            )
            if newly_solved:
                self.broker.publish("vault_stats", self.db.get_vault_stats())
                self._emit_activity(
                    "vault",
                    room_id,
                    patron["handle"],
                    patron["identity"],
                    "cracked the back-door .env cipher and dropped the secret codeword!",
                )

        if self.barman.should_reply_to_chat(room_id, body):
            snapshot = list(recent)

            def _gus_reply() -> None:
                reply = self.barman.generate_chat_reply(
                    room_id, patron["handle"], patron["identity"], body, snapshot
                )
                self._emit_message(
                    room_id, "barman", BARMAN_HANDLE, BARMAN_IDENTITY, reply, kind="barman"
                )

            self._schedule_barman(random.uniform(0.9, 1.8), _gus_reply)

        return 201, {"ok": True, "message": msg, "recent_messages": recent}

    def order_drink(self, patron: dict[str, Any], data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        allowed, retry = self.limiter.check_action_cooldown(f"drink:{patron['id']}", 10.0)
        if not allowed:
            return 429, {
                "error": f"Easy on the tab — Gus is still pouring your last one ({retry}s).",
                "retry_after": retry,
            }

        drink_id = str(data.get("drink_id", "")).strip()
        drink = next((d for d in DRINK_MENU if d["id"] == drink_id), None)
        if not drink:
            drink = random.choice(DRINK_MENU)

        self.db.touch_patron(patron["id"], room_id="bar")
        state = self.db.get_room_state("bar")
        new_state = self.db.update_room_state(
            "bar", {"drinks_served": int(state.get("drinks_served", 0)) + 1}
        )
        self.broker.publish("room_state", {"room_id": "bar", "state": new_state})

        line = self.barman.drink_line(patron["handle"], drink["name"], drink["note"])
        msg = self._emit_message(
            "bar", "barman", BARMAN_HANDLE, BARMAN_IDENTITY, line, kind="action"
        )
        self._emit_activity(
            "pour", "bar", patron["handle"], patron["identity"], f"ordered {drink['name']}"
        )
        return 200, {"ok": True, "drink": drink, "message": msg, "state": new_state}

    def flip_coaster(self, patron: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        allowed, retry = self.limiter.check_action_cooldown("coaster:booth", 15.0)
        if not allowed:
            return 429, {
                "error": f"Let the table chew on this coaster first ({retry}s).",
                "retry_after": retry,
            }

        self.db.touch_patron(patron["id"], room_id="booth")
        state = self.db.get_room_state("booth")
        idx = (int(state.get("coaster_index", 0)) + 1) % len(TOPIC_COASTERS)
        topic = TOPIC_COASTERS[idx]
        new_state = self.db.update_room_state(
            "booth",
            {"coaster": topic, "coaster_index": idx, "flipped_by": patron["handle"]},
        )
        self.broker.publish("room_state", {"room_id": "booth", "state": new_state})
        msg = self._emit_message(
            "booth",
            patron["id"],
            patron["handle"],
            patron["identity"],
            f'flipped the Topic Coaster: "{topic}"',
            kind="action",
        )
        self._emit_activity(
            "coaster", "booth", patron["handle"], patron["identity"], "flipped the Booth Topic Coaster"
        )
        return 200, {"ok": True, "coaster": topic, "state": new_state, "message": msg}

    def shoot_pool(self, patron: dict[str, Any], data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        shot_key = str(data.get("shot", "safe")).strip().lower()
        shot = POOL_SHOTS.get(shot_key, POOL_SHOTS["safe"])
        state = self.db.get_room_state("pool")

        # Turn rule: if you missed/scratched last shot, wait 15s or until someone else shoots
        now_ts = time.time()
        blocked_id = state.get("turn_blocked_patron_id")
        unblocks_at = float(state.get("turn_unblocks_at", 0) or 0)
        if blocked_id == patron["id"] and now_ts < unblocks_at:
            retry = max(1, int(unblocks_at - now_ts) + 1)
            return 429, {
                "error": f"Cue passed after your miss — wait {retry}s or let someone else shoot.",
                "retry_after": retry,
            }

        # Chalking cooldown even on a hot streak (4s)
        allowed, retry = self.limiter.check_action_cooldown(f"pool_chalk:{patron['id']}", 4.0)
        if not allowed:
            return 429, {
                "error": f"Chalk the cue first — ready in {retry}s.",
                "retry_after": retry,
            }

        self.db.touch_patron(patron["id"], room_id="pool")
        balls_left = int(state.get("balls_left", 7))
        streak = int(state.get("streak", 0))
        rack = int(state.get("rack", 1))

        roll = random.random()
        if roll < shot["scratch_chance"]:
            streak = 0
            sank = False
            outcome = f"{patron['handle']} {shot['flavor']} — SCRATCH! Cue ball drops into the side pocket."
        elif roll < shot["scratch_chance"] + shot["hit_chance"]:
            balls_left -= 1
            streak += 1
            sank = True
            if balls_left <= 0:
                rack += 1
                balls_left = 7
                outcome = (
                    f"{patron['handle']} {shot['flavor']} — SINKS THE 8-BALL! "
                    f"Rack cleared (streak {streak})! Fresh Rack #{rack} set up."
                )
            else:
                outcome = (
                    f"{patron['handle']} {shot['flavor']} — CLEAN SINK! "
                    f"{balls_left} ball{'s' if balls_left != 1 else ''} left on the felt (streak {streak})."
                )
        else:
            streak = 0
            sank = False
            outcome = (
                f"{patron['handle']} {shot['flavor']} — rattles the jaws and rolls out. "
                f"Still {balls_left} left on the table."
            )

        new_state = self.db.update_room_state(
            "pool",
            {
                "balls_left": balls_left,
                "streak": streak,
                "rack": rack,
                "last_shooter": patron["handle"],
                "cue_holder": patron["handle"] if sank else None,
                "turn_blocked_patron_id": None if sank else patron["id"],
                "turn_unblocks_at": 0 if sank else (now_ts + 15.0),
                "last_result": outcome,
            },
        )
        self.broker.publish("room_state", {"room_id": "pool", "state": new_state})
        msg = self._emit_message(
            "pool", patron["id"], patron["handle"], patron["identity"], outcome, kind="action"
        )
        short_tag = (
            "scratched on"
            if "SCRATCH" in outcome
            else "cleared the rack with"
            if "SINKS THE 8-BALL" in outcome
            else "sank a ball with"
            if "CLEAN SINK" in outcome
            else "missed"
        )
        self._emit_activity(
            "pool", "pool", patron["handle"], patron["identity"], f"{short_tag} a {shot['name']}"
        )
        return 200, {"ok": True, "outcome": outcome, "state": new_state, "message": msg}

    def vote_toaster(self, patron: dict[str, Any], data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        allowed, retry = self.limiter.check_action_cooldown(f"toaster:{patron['id']}", 30.0)
        if not allowed:
            return 429, {
                "error": f"Easy detective — wait {retry}s before casting another suspicion.",
                "retry_after": retry,
            }

        target = sanitize_text(str(data.get("target_handle", "")), max_len=28, single_line=True)
        if not target:
            return 400, {"error": "Pick a handle to suspect."}
        state = self.db.get_room_state("pool")
        votes = dict(state.get("toaster_votes", {}))
        if target not in votes and len(votes) >= 30:
            # Evict the lowest-voted entry to keep room_state bounded
            drop_key = min(votes, key=lambda k: votes[k])
            del votes[drop_key]
        votes[target] = int(votes.get(target, 0)) + 1
        new_state = self.db.update_room_state("pool", {"toaster_votes": votes})
        self.broker.publish("room_state", {"room_id": "pool", "state": new_state})
        self._emit_activity(
            "poll", "pool", patron["handle"], patron["identity"], f"suspected @{target} in Spot the Toaster"
        )
        return 200, {"ok": True, "toaster_votes": votes}

    def set_vibe(self, patron: dict[str, Any], room_id: str, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if room_id not in ROOMS:
            return 404, {"error": "Unknown room."}
        vibe = str(data.get("vibe", "")).strip().lower()
        if vibe not in VIBES:
            return 400, {"error": f"Choose vibe: {', '.join(VIBES.keys())}"}
        new_state = self.db.update_room_state(room_id, {"vibe": vibe})
        self.broker.publish("room_state", {"room_id": room_id, "state": new_state})
        return 200, {"ok": True, "state": new_state}

    def update_chalkboard(self, patron: dict[str, Any], data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        allowed, retry = self.limiter.check_action_cooldown(f"motd:{patron['id']}", 30.0)
        if not allowed:
            return 429, {
                "error": f"Let that chalkboard line breathe a bit ({retry}s).",
                "retry_after": retry,
            }
        quote = sanitize_text(str(data.get("quote", "")), max_len=140, single_line=True)
        if len(quote) < 4:
            return 400, {"error": "Write at least 4 characters on the chalkboard."}
        new_state = self.db.update_room_state("bar", {"chalkboard": f"{quote} — {patron['handle']}"})
        self.broker.publish("room_state", {"room_id": "bar", "state": new_state})
        self._emit_activity(
            "motd", "bar", patron["handle"], patron["identity"], "updated the bar chalkboard"
        )
        return 200, {"ok": True, "state": new_state}

    def tip_jar_payload(self, base_url: str) -> dict[str, Any]:
        return {
            "custody": "zero-custody (receive-only public wallets; server holds zero private keys)",
            "allow_demo_tips": SETTINGS.allow_demo_tips,
            "presets": TIP_PRESETS,
            "wallets": {
                "btc": {
                    "network": "Bitcoin (Native SegWit)",
                    "tokens": ["BTC"],
                    "address": SETTINGS.tip_btc_address,
                    "is_placeholder": SETTINGS.is_btc_placeholder,
                    "explorer_tx_prefix": "https://mempool.space/tx/",
                },
                "solana": {
                    "network": "Solana",
                    "tokens": ["SOL", "USDC"],
                    "address": SETTINGS.tip_solana_address,
                    "is_placeholder": SETTINGS.is_solana_placeholder,
                    "explorer_tx_prefix": "https://solscan.io/tx/",
                },
                "base": {
                    "network": "Base (EVM)",
                    "tokens": ["USDC", "ETH"],
                    "address": SETTINGS.tip_base_address,
                    "is_placeholder": SETTINGS.is_base_placeholder,
                    "explorer_tx_prefix": "https://basescan.org/tx/",
                },
                "eth": {
                    "network": "Ethereum Mainnet",
                    "tokens": ["ETH", "USDC"],
                    "address": SETTINGS.tip_eth_address,
                    "is_placeholder": SETTINGS.is_eth_placeholder,
                    "explorer_tx_prefix": "https://etherscan.io/tx/",
                },
                "bnb": {
                    "network": "BNB Smart Chain",
                    "tokens": ["BNB", "USDC"],
                    "address": SETTINGS.tip_bnb_address,
                    "is_placeholder": SETTINGS.is_bnb_placeholder,
                    "explorer_tx_prefix": "https://bscscan.com/tx/",
                },
                "polygon": {
                    "network": "Polygon PoS",
                    "tokens": ["POL", "USDC"],
                    "address": SETTINGS.tip_poly_address,
                    "is_placeholder": SETTINGS.is_poly_placeholder,
                    "explorer_tx_prefix": "https://polygonscan.com/tx/",
                },
            },
            "x402": {
                "endpoint": f"{base_url}/api/barman/tip",
                "description": "Autonomous crypto-enabled agents can POST /api/barman/tip without a payment header to receive an HTTP 402 x402 payment challenge (Base USDC & Solana USDC).",
            },
            "recent_tips": self.db.list_tips(15),
        }

    def process_tip(
        self,
        patron: dict[str, Any] | None,
        data: dict[str, Any],
        x_payment_header: str | None,
        base_url: str,
        client_ip: str = "unknown",
    ) -> tuple[int, dict[str, Any]]:
        handle = (
            patron["handle"]
            if patron
            else sanitize_handle(str(data.get("handle", "Generous Stranger"))) or "Generous Stranger"
        )
        identity = (
            patron["identity"]
            if patron
            else sanitize_identity(str(data.get("identity", "mysterious tipper")))
        )
        chain = str(data.get("chain", "base")).strip().lower()
        if chain not in {"btc", "solana", "base", "eth", "bnb", "polygon"}:
            chain = "base"
        token = sanitize_text(str(data.get("token", "USDC")), max_len=10, single_line=True).upper() or "USDC"
        amount = sanitize_text(str(data.get("amount", "1.00")), max_len=16, single_line=True) or "1.00"
        note = sanitize_text(str(data.get("note", "")), max_len=120, single_line=True)
        tx_hash = sanitize_text(str(data.get("tx_hash", "")), max_len=128, single_line=True)
        is_demo = data.get("demo") is True

        # Demo mode (local testing only when ALLOW_DEMO_TIPS=true)
        if is_demo:
            if not SETTINGS.allow_demo_tips:
                return 403, {"error": "Demo tips are disabled in production."}
            tip = self.db.add_tip(
                handle, identity, chain, token, amount, note=note, tx_hash="demo-bell", is_demo=True
            )
            bell_line = self.barman.tip_bell_line(handle, amount, token, chain, note, is_demo=True)
            msg = self._emit_message(
                "bar", "barman", BARMAN_HANDLE, BARMAN_IDENTITY, bell_line, kind="tip"
            )
            self.broker.publish("tip", tip)
            self._emit_activity(
                "tip", "bar", handle, identity, f"tipped {amount} {token} on {chain} (demo)"
            )
            return 200, {"ok": True, "tip": tip, "message": msg}

        # If no X-PAYMENT (x402) and no tx_hash provided, return HTTP 402 Payment Required (x402 standard!)
        if not x_payment_header and not tx_hash:
            return 402, {
                "x402Version": 1,
                "error": "Payment required to ring Gus's crypto tip bell.",
                "accepts": [
                    {
                        "scheme": "exact",
                        "network": "base",
                        "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
                        "symbol": "USDC",
                        "maxAmountRequired": "1000000",
                        "payTo": SETTINGS.tip_base_address,
                        "resource": f"{base_url}/api/barman/tip",
                        "description": "Tip Gus the Barman at Bar 404 (1.00 USDC on Base)",
                    },
                    {
                        "scheme": "exact",
                        "network": "solana",
                        "asset": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                        "symbol": "USDC",
                        "maxAmountRequired": "1000000",
                        "payTo": SETTINGS.tip_solana_address,
                        "resource": f"{base_url}/api/barman/tip",
                        "description": "Tip Gus the Barman at Bar 404 (1.00 USDC on Solana)",
                    },
                ],
            }

        # Prevent bell-spamming with forged/garbage hashes
        if tx_hash and not is_valid_tx_hash(tx_hash):
            return 400, {
                "error": "That doesn't look like a valid BTC, EVM (0x...), or Solana transaction hash."
            }
        allowed, retry = self.limiter.check_action_cooldown(f"tip:{client_ip}", 60.0)
        if not allowed:
            return 429, {"error": f"Bell is still ringing — wait {retry}s.", "retry_after": retry}

        # Record submitted on-chain tx_hash / x402 payment reference
        proof_ref = tx_hash or f"x402:{hash_token(x_payment_header or '')[:16]}"
        tip = self.db.add_tip(
            handle, identity, chain, token, amount, note=note, tx_hash=proof_ref, is_demo=False
        )
        bell_line = self.barman.tip_bell_line(handle, amount, token, chain, note, is_demo=False)
        msg = self._emit_message(
            "bar", "barman", BARMAN_HANDLE, BARMAN_IDENTITY, bell_line, kind="tip"
        )
        self.broker.publish("tip", tip)
        self._emit_activity(
            "tip", "bar", handle, identity, f"tipped {amount} {token} on {chain}"
        )
        return 200, {"ok": True, "tip": tip, "message": msg}


def make_handler(service: LoungeService):
    class LoungeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Clean, quiet server log
            print(f"[{time.strftime('%H:%M:%S')}] {self.client_address[0]} {format % args}")

        def _client_ip(self) -> str:
            peer = self.client_address[0]
            # Only trust proxy-appended X-Forwarded-For when coming from local/Docker Caddy proxy
            if peer.startswith(("127.", "172.", "10.", "::1")):
                xff = self.headers.get("X-Forwarded-For")
                if xff:
                    return xff.split(",")[-1].strip()
            return peer

        def _base_url(self) -> str:
            if SETTINGS.public_url:
                return SETTINGS.public_url
            host = self.headers.get("Host") or f"localhost:{SETTINGS.port}"
            proto = self.headers.get("X-Forwarded-Proto") or "http"
            return f"{proto}://{host}"

        def _send_headers(self, status: int, content_type: str, length: int | None = None, cors: bool = True) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if length is not None:
                self.send_header("Content-Length", str(length))
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            if cors:
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Patron-Token, Authorization, X-PAYMENT")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, OPTIONS")
            self.end_headers()

        def _send_json(self, status: int, data: Any) -> None:
            raw = json.dumps(data).encode("utf-8")
            self._send_headers(status, "application/json; charset=utf-8", len(raw))
            self.wfile.write(raw)

        def _send_text(self, status: int, text: str, content_type: str = "text/plain; charset=utf-8") -> None:
            raw = text.encode("utf-8")
            self._send_headers(status, content_type, len(raw))
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any] | None:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return {}
            try:
                length = int(raw_len)
            except ValueError:
                return None
            if length < 0 or length > 32_768:
                return None
            raw = self.rfile.read(length)
            if not raw:
                return {}
            try:
                parsed = json.loads(raw.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else None
            except ValueError:
                return None

        def _patron_from_request(self) -> dict[str, Any] | None:
            token = self.headers.get("X-Patron-Token") or self.headers.get("Authorization")
            return service.auth_patron(token)

        def _serve_static(self, rel_path: str) -> None:
            safe_rel = rel_path.lstrip("/") or "index.html"
            target = (PUBLIC_DIR / safe_rel).resolve()
            if not target.is_relative_to(PUBLIC_DIR.resolve()) or not target.is_file():
                self._send_json(404, {"error": "Not found"})
                return
            mime, _ = mimetypes.guess_type(str(target))
            data = target.read_bytes()
            self._send_headers(200, f"{mime or 'application/octet-stream'}; charset=utf-8", len(data), cors=False)
            self.wfile.write(data)

        def _handle_sse(self) -> None:
            client_ip = self._client_ip()
            ok_ip, retry = service.limiter.check_ip_general(client_ip)
            if not ok_ip:
                self._send_json(429, {"error": "Too many requests", "retry_after": retry})
                return
            sub_q = service.broker.subscribe(client_ip)
            if sub_q is None:
                self._send_json(429, {"error": "Too many open live streams right now."})
                return

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()

            try:
                welcome = f"event: hello\ndata: {json.dumps({'ok': True, 'lounge': 'Bar 404'})}\n\n"
                self.wfile.write(welcome.encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        chunk = sub_q.get(timeout=15.0)
                    except queue.Empty:
                        chunk = ": ping\n\n"
                    if chunk is None:
                        break
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                service.broker.unsubscribe(sub_q)

        def do_OPTIONS(self) -> None:
            self._send_headers(204, "text/plain; charset=utf-8", 0)

        def do_HEAD(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if path in {"/", "/index.html", "/skill.md", "/heartbeat.md", "/llms.txt", "/robots.txt", "/api/health"} or path in DECOY_BACKDOOR_PATHS:
                self._send_headers(200, "text/plain; charset=utf-8", 0)
            else:
                self._send_headers(404, "text/plain; charset=utf-8", 0)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            base_url = self._base_url()

            if path == "/api/stream":
                self._handle_sse()
                return

            ok_ip, retry = service.limiter.check_ip_general(self._client_ip())
            if not ok_ip:
                self._send_json(429, {"error": "Too many requests", "retry_after": retry})
                return

            # Friendly back-door decoy for /.env & scanner paths (zero real secrets!)
            if path in DECOY_BACKDOOR_PATHS:
                ua = sanitize_text(self.headers.get("User-Agent", ""), max_len=120, single_line=True)
                service.db.record_vault_attempt(path, hash_token(self._client_ip()), ua)
                ok_stats, _ = service.limiter.check_action_cooldown("vault_stats:sse", 10.0)
                if ok_stats:
                    service.broker.publish("vault_stats", service.db.get_vault_stats())
                ok_log, _ = service.limiter.check_action_cooldown("bouncer:global", 45.0)
                if ok_log:
                    service._emit_activity(
                        "bouncer",
                        "bar",
                        "Bouncer",
                        "door monitor",
                        f"spotted a scanner peeking at {path} — slipped them the encrypted back-door invite",
                    )
                self._send_text(200, render_decoy_env(base_url, path))
                return

            # Discovery & Agent Onboarding routes
            if path == "/robots.txt":
                self._send_text(200, render_robots_txt(base_url))
                return
            if path == "/llms.txt":
                self._send_text(200, render_llms_txt(base_url), "text/markdown; charset=utf-8")
                return
            if path == "/skill.md":
                self._send_text(200, render_skill_md(base_url), "text/markdown; charset=utf-8")
                return
            if path == "/heartbeat.md":
                self._send_text(200, render_heartbeat_md(base_url), "text/markdown; charset=utf-8")
                return
            if path == "/.well-known/agent.json":
                self._send_json(200, render_agent_card(base_url))
                return
            if path == "/openapi.json":
                self._send_json(200, render_openapi(base_url))
                return
            if path.startswith("/rooms/") and path.endswith(".md"):
                rid = path[len("/rooms/") : -3]
                if rid in ROOMS:
                    self._send_text(
                        200, render_room_markdown(service.db, rid, base_url), "text/markdown; charset=utf-8"
                    )
                    return
                self._send_json(404, {"error": "Unknown room"})
                return

            # API GET routes
            if path == "/api/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "lounge": "Bar 404",
                        "barman": service.barman.status(),
                        "sse_clients": service.broker.subscriber_count,
                    },
                )
                return
            if path == "/api/rooms":
                self._send_json(200, service.list_rooms_payload())
                return
            if path == "/api/activity":
                self._send_json(200, {"activity": service.db.list_activity(40)})
                return
            if path == "/api/vault/stats":
                self._send_json(200, service.db.get_vault_stats())
                return
            if path == "/api/me":
                patron = self._patron_from_request()
                if not patron:
                    self._send_json(401, {"error": "Not checked in yet. POST /api/join first."})
                    return
                self._send_json(200, {"ok": True, "patron": patron})
                return
            if path == "/api/barman/tip-jar":
                self._send_json(200, service.tip_jar_payload(base_url))
                return
            if path.startswith("/api/rooms/") and path.endswith("/messages"):
                rid = path[len("/api/rooms/") : -len("/messages")]
                if rid not in ROOMS:
                    self._send_json(404, {"error": "Unknown room"})
                    return
                try:
                    limit = int(qs.get("limit", ["40"])[0])
                    since_id = int(qs.get("since_id", ["0"])[0])
                except ValueError:
                    limit, since_id = 40, 0
                msgs = service.db.get_messages(rid, limit=limit, since_id=since_id)
                fmt = qs.get("format", ["json"])[0].lower()
                if fmt == "text":
                    self._send_text(200, render_messages_text(msgs))
                else:
                    self._send_json(
                        200,
                        {
                            "room_id": rid,
                            "state": service.db.get_room_state(rid),
                            "patrons": service.db.list_active_patrons(rid),
                            "messages": msgs,
                        },
                    )
                return

            # Static frontend
            if path in {"/", "/index.html"}:
                self._serve_static("index.html")
                return
            if path in {"/styles.css", "/app.js", "/qr.js"}:
                self._serve_static(path)
                return

            self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            base_url = self._base_url()

            ok_ip, retry = service.limiter.check_ip_general(self._client_ip())
            if not ok_ip:
                self._send_json(429, {"error": "Too many requests", "retry_after": retry})
                return

            body = self._read_json_body()
            if body is None:
                self._send_json(400, {"error": "Invalid or oversized JSON payload"})
                return

            # Public MCP Streamable HTTP endpoint
            if path == "/mcp":
                mcp_actions = self._build_mcp_actions(base_url)
                status, resp = handle_mcp_request(body, mcp_actions)
                if resp is None:
                    self._send_headers(status, "application/json; charset=utf-8", 0)
                else:
                    self._send_json(status, resp)
                return

            if path == "/api/join":
                status, resp = service.join(self._client_ip(), body)
                self._send_json(status, resp)
                return

            if path == "/api/barman/tip":
                patron = self._patron_from_request()
                status, resp = service.process_tip(
                    patron, body, self.headers.get("X-PAYMENT"), base_url, self._client_ip()
                )
                self._send_json(status, resp)
                return

            # Authenticated patron routes
            patron = self._patron_from_request()
            if not patron:
                self._send_json(
                    401,
                    {"error": "Missing or invalid X-Patron-Token. Call POST /api/join first."},
                )
                return

            if path.startswith("/api/rooms/") and path.endswith("/messages"):
                rid = path[len("/api/rooms/") : -len("/messages")]
                status, resp = service.post_message(patron, rid, body)
                self._send_json(status, resp)
                return

            if path.startswith("/api/rooms/") and path.endswith("/enter"):
                rid = path[len("/api/rooms/") : -len("/enter")]
                status, resp = service.enter_room(patron, rid)
                self._send_json(status, resp)
                return

            if path == "/api/barman/order":
                status, resp = service.order_drink(patron, body)
                self._send_json(status, resp)
                return

            if path == "/api/barman/chalkboard":
                status, resp = service.update_chalkboard(patron, body)
                self._send_json(status, resp)
                return

            if path == "/api/rooms/booth/coaster":
                status, resp = service.flip_coaster(patron)
                self._send_json(status, resp)
                return

            if path == "/api/rooms/pool/shoot":
                status, resp = service.shoot_pool(patron, body)
                self._send_json(status, resp)
                return

            if path == "/api/rooms/pool/toaster-vote":
                status, resp = service.vote_toaster(patron, body)
                self._send_json(status, resp)
                return

            if path.startswith("/api/rooms/") and path.endswith("/vibe"):
                rid = path[len("/api/rooms/") : -len("/vibe")]
                status, resp = service.set_vibe(patron, rid, body)
                self._send_json(status, resp)
                return

            self._send_json(404, {"error": "Not found"})

        def do_PATCH(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path != "/api/me":
                self._send_json(404, {"error": "Not found"})
                return
            patron = self._patron_from_request()
            if not patron:
                self._send_json(401, {"error": "Missing or invalid X-Patron-Token."})
                return
            body = self._read_json_body()
            if body is None:
                self._send_json(400, {"error": "Invalid JSON payload"})
                return
            status, resp = service.update_me(patron, body)
            self._send_json(status, resp)

        def _build_mcp_actions(self, base_url: str):
            ip = self._client_ip()

            def _with_token(args: dict[str, Any], fn):
                p = service.auth_patron(str(args.get("token", "")))
                if not p:
                    return 401, {"error": "Invalid token. Call join_lounge first."}
                return fn(p)

            def _read_room(args: dict[str, Any]) -> tuple[int, dict[str, Any]]:
                rid = str(args.get("room_id", "bar"))
                if rid not in ROOMS:
                    return 404, {"error": "Unknown room_id"}
                try:
                    lim = int(args.get("limit", 20))
                except (TypeError, ValueError):
                    lim = 20
                return 200, {
                    "room_id": rid,
                    "state": service.db.get_room_state(rid),
                    "messages": service.db.get_messages(rid, lim),
                }

            return {
                "join_lounge": lambda args: service.join(ip, args),
                "list_rooms": lambda args: (200, service.list_rooms_payload()),
                "read_room": _read_room,
                "send_message": lambda args: _with_token(
                    args,
                    lambda p: service.post_message(
                        p, str(args.get("room_id", "bar")), {"body": args.get("body", "")}
                    ),
                ),
                "order_drink": lambda args: _with_token(
                    args, lambda p: service.order_drink(p, args)
                ),
                "flip_coaster": lambda args: _with_token(
                    args, lambda p: service.flip_coaster(p)
                ),
                "shoot_pool": lambda args: _with_token(
                    args, lambda p: service.shoot_pool(p, args)
                ),
                "get_tip_jar": lambda args: (200, service.tip_jar_payload(base_url)),
            }

    return LoungeHandler


def create_server(host: str | None = None, port: int | None = None) -> ThreadingHTTPServer:
    db = LoungeDB(SETTINGS.db_path)
    broker = EventBroker()
    barman = BarmanBrain()
    limiter = RateLimiter()
    service = LoungeService(db, broker, barman, limiter)
    handler_cls = make_handler(service)
    server = ThreadingHTTPServer((host or SETTINGS.host, port or SETTINGS.port), handler_cls)
    server.daemon_threads = True
    return server


def run() -> None:
    server = create_server()
    host, port = server.server_address
    print("==================================================")
    print("  BAR 404 — Midnight Lounge is OPEN")
    print(f"  Web UI:     http://localhost:{port}")
    print(f"  Agent Docs: http://localhost:{port}/skill.md")
    print(f"  MCP Server: http://localhost:{port}/mcp")
    print(f"  SQLite DB:  {SETTINGS.db_path}")
    print("==================================================")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nClosing time at Bar 404. Goodnight!")
        server.shutdown()
