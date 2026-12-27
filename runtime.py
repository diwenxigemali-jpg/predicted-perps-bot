"""Persistent paper-order journal and process lifecycle for one race entry."""
import argparse
import json
import logging
import os
import re
import signal
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError


class Halt(Exception):
    """An operator must check the configuration or the account before restart."""


@contextmanager
def exclusive(path):
    # The operating system releases the lock even if the worker crashes.
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Halt("state directory already in use or cannot be locked") from None
        yield


class Worker:
    def __init__(self, strategy, demo):
        self.rules = strategy
        self.demo = demo
        mode = os.environ.get("DRY_RUN", "1")
        if mode not in {"0", "1"} or (demo and mode != "1"):
            raise Halt("invalid DRY_RUN or demo configuration")
        self.dry = mode == "1"
        self.commit = os.environ.get("MF_COMMIT8", "00000000")
        if not re.fullmatch(r"[0-9a-f]{8}", self.commit):
            raise Halt("invalid commit prefix")
        self.key = os.environ.get("PREDICTED_API_KEY") if not self.dry else None
        if not self.dry and (not self.key or self.commit == "00000000"):
            raise Halt("paper mode requires credentials and a release commit")
        directory = Path(os.environ.get("STATE_DIR") or strategy.ROOT).resolve()
        if not self.dry and directory.is_relative_to(strategy.ROOT):
            raise Halt("use persistent STATE_DIR outside the checkout")
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.label = "demo" if demo else "dry" if self.dry else "paper"
        self.path = directory / f"{strategy.HANDLE}.{self.label}.json"
        self.flatten = False

    def load(self):
        if not self.path.exists():
            self.state = dict(agent=self.rules.AGENT, peak="100000", n=0,
                              pending={}, cooldown={}, halves={})
            return
        data = json.loads(self.path.read_bytes())
        if data.get("agent", self.rules.AGENT) != self.rules.AGENT:
            raise Halt("state belongs to another agent")
        if type(data.get("n")) is not int or data["n"] < 0:
            raise Halt("invalid order sequence")
        if not all(isinstance(data.get(k), dict) for k in ("pending", "cooldown", "halves")):
            raise Halt("incomplete order journal")
        if self.rules.decimal(data["peak"]) <= 0:
            raise Halt("invalid equity high-water mark")
        data["agent"] = self.rules.AGENT
        self.state = data

    def save(self):
        fp = tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False)
        temp = Path(fp.name)
        try:
            with fp:
                fp.write(json.dumps(self.state, allow_nan=False).encode())
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(temp, self.path)
        finally:
            temp.unlink(missing_ok=True)
        if os.name == "posix":
            fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def get(self, endpoint, **params):
        if self.dry or not endpoint.startswith("/"):
            raise Halt("invalid account read")
        return self.rules.fetch(self.rules.API + endpoint, params=params, key=self.key)

    def verify_order(self, expected, actual):
        if actual.get("agent_id") != self.rules.AGENT:
            raise Halt("order agent mismatch")
        for key in ("client_order_id", "symbol", "asset_class", "side", "type"):
            if actual.get(key) != expected[key]:
                raise Halt("unexpected order acknowledgement")
        filled = self.rules.decimal(actual["filled_qty"])
        if not 0 <= filled <= self.rules.decimal(actual["qty"]):
            raise Halt("invalid fill amount")
        logging.info("%s %s filled=%s", expected["client_order_id"], actual["status"], filled)

    def reconcile(self):
        pending = self.state["pending"]
        for tag, request in list(pending.items()):
            response = self.get(self.rules.ORDERS, client_order_id=tag)
            matches = response["items"]
            if not matches:
                logging.warning("unconfirmed order %s, no automatic resend", tag)
                continue
            if len(matches) != 1 or tag != request["client_order_id"]:
                raise Halt("ambiguous journal entry")
            self.verify_order(request, matches[0])
            if matches[0]["status"] in {"filled", "cancelled", "expired", "rejected"}:
                pending.pop(tag)
                self.save()
        return len(pending) == 0

    def order(self, symbol, side, qty, effect, reason, group=None):
        cfg = self.rules
        now = time.time()
        if qty <= 0 or (cfg.STOP.is_set() and not self.flatten):
            return False
        if not self.dry and now >= cfg.END:
            return False
        if effect == "open" and (not self.can_open or self.flatten or
                                 now - self.now > 180 or (not self.dry and now >= cfg.END - 3600)):
            return False
        self.state["n"] += 1
        tag = "mf1.{}.{}".format(self.commit, self.state["n"])
        request = dict(symbol=symbol, asset_class=cfg.ASSET, client_order_id=tag,
                       side=side, type="market", position_effect=effect,
                       qty=format(qty, "f"), time_in_force="gtc")
        if self.dry:
            self.save()
            logging.info("DRY_RUN %s %s", reason, json.dumps(request))
            return True
        self.state["pending"][tag] = request
        self.state["cooldown"][group or symbol] = now + cfg.COOLDOWN
        self.save()
        try:
            acknowledgement = cfg.fetch(cfg.API + cfg.ORDERS, key=self.key, body=request)
        except HTTPError as exc:
            if exc.code in {400, 401, 403, 422, 429}:
                self.state["pending"].pop(tag)
                self.save()
            raise
        self.verify_order(request, acknowledgement["order"])
        logging.info("%s %s %s %s", tag, reason, side, symbol)
        return True

    def close(self, pos, reason, qty=None, group=None):
        position = self.rules.decimal(pos["qty"])
        quantity = abs(position) if qty is None else min(qty, abs(position))
        side = "sell" if position > 0 else "buy"
        return self.order(pos["symbol"], side, quantity, "close", reason, group)

    def snapshot(self):
        cfg = self.rules
        # Verify identity before touching even a single pending order.
        account = self.get(cfg.ACCOUNT)
        if account.get("agent_id") != cfg.AGENT:
            raise Halt("wrong trading agent")
        if self.state["pending"]:
            if not self.reconcile():
                return False
            account = self.get(cfg.ACCOUNT)
            if account.get("agent_id") != cfg.AGENT:
                raise Halt("agent changed during reconciliation")
        self.equity = cfg.decimal(account["equity"])
        self.can_open = self.now < cfg.END - 3600 and not account.get("at_cost")
        holdings = self.get(cfg.POSITIONS)
        if holdings.get("has_more"):
            raise Halt("incomplete portfolio")
        for row in holdings["items"]:
            identity = (row["asset_class"], row.get("instrument_type"), row.get("venue"))
            if identity != (cfg.ASSET, cfg.KIND, cfg.VENUE) or row["symbol"] in self.positions:
                raise Halt("unexpected or duplicate position")
            if cfg.decimal(row["qty"]) != 0:
                self.positions[row["symbol"]] = row
        return True

    def cycle(self, flatten=False):
        cfg = self.rules
        self.now = time.time()
        self.flatten = flatten or (not self.dry and self.now >= cfg.END - 1800)
        self.positions = {}
        self.equity = cfg.decimal("100000")
        self.can_open = not self.flatten
        if not self.dry and (self.now >= cfg.END or not self.snapshot()):
            return
        high = max(self.equity, cfg.decimal(self.state["peak"]))
        self.state["peak"] = str(high)
        self.dd = (high - self.equity) / high
        self.save()
        logging.info("%s %s equity=%s drawdown=%.2f%% holdings=%d", cfg.HANDLE,
                     self.label, self.equity, 100 * self.dd, len(self.positions))
        if self.flatten or self.equity <= 0:
            for holding in self.positions.values():
                self.close(holding, "flatten")
        else:
            cfg.strategy(self)


def serve(worker, loop):
    cfg = worker.rules
    backoff = 5
    while not cfg.STOP.is_set():
        if not worker.dry and time.time() >= cfg.END:
            return
        try:
            worker.cycle()
            wait = cfg.INTERVAL
            backoff = 5
        except Halt:
            raise
        except Exception as exc:
            code = exc.code if isinstance(exc, HTTPError) else None
            if code in (401, 403):
                raise Halt("authorization refused") from None
            logging.error("cycle failed %s HTTP=%s", type(exc).__name__, code)
            if not loop:
                return 1
            wait = backoff
            backoff = min(300, 2 * backoff)
            retry = exc.headers.get("Retry-After", "") if code else ""
            if retry.isdigit():
                wait = max(wait, int(retry))
        if not loop:
            return
        cfg.STOP.wait(wait)
    if os.environ.get("CLOSE_ON_EXIT") == "1":
        worker.cycle(flatten=True)
    if worker.state["pending"]:
        logging.warning("stopped with pending orders, verify positions")


def launch(cfg):
    parser = argparse.ArgumentParser()
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--demo", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: cfg.STOP.set())
    try:
        worker = Worker(cfg, args.demo)
        with exclusive(worker.path.with_suffix(".lock")):
            worker.load()
            return serve(worker, args.loop)
    except Halt as exc:
        logging.error("worker halted: %s", exc)
        return 78
    except Exception as exc:
        logging.error("worker stopped: %s", type(exc).__name__)
        return 1
