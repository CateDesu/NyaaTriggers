from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import time
from time import monotonic as _wait_clock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from nyaatriggers.telesto_client import MarkerDelivery, TelestoClient, party_members_message
from nyaatriggers.ui.automarkers_tab import AutomarkersTabMixin
from nyaatriggers.ui.instance_tab import InstanceTabMixin
from nyaatriggers.umad_chains import (
    ACCELERATION_BOMB, COMPRESSED_WATER, FORKED_LIGHTNING, BlackHoleChains, CursedShriekPairs, GrandCrossSpreads,
    GrandCrossPairs, StatusPairs,
)
from tests.test_overlay_retention import OverlayHost


A, B, C, D = (f"1000000{i}" for i in range(1, 5))


def wait_for(predicate, timeout=4):
    deadline = _wait_clock() + timeout
    while _wait_clock() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class Endpoint:
    def __init__(self, actors=(A, B, C, D)):
        self.actors = tuple(actors)

    def __enter__(self):
        self.requests = []
        self.commands = []
        self.code = 200
        self.command_codes = {}
        self.stall = False
        self.entered = threading.Event()
        self.release = threading.Event()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.requests.append(message)
                if message["type"] == "ExecuteCommand":
                    owner.commands.append(message["payload"]["command"])
                if owner.stall:
                    owner.entered.set()
                    owner.release.wait(3)
                body = b"null"
                if message["type"] == "GetPartyMembers":
                    body = json.dumps({"id": message["id"], "response": [
                        {"actor": actor, "order": slot}
                        for slot, actor in enumerate(owner.actors, 1)]}).encode()
                try:
                    command = message.get("payload", {}).get("command")
                    self.send_response(owner.command_codes.get(command, owner.code))
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": .02}, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/"
        return self

    def __exit__(self, *_args):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)


class Host(AutomarkersTabMixin, InstanceTabMixin):
    def __init__(self, client):
        self._telesto_client = client
        self._settings = {"telesto_enabled": True}
        self._current_fight_tag = "UMAD"
        self._me_id = ""
        self._me_name = ""
        self._umad_actor_names = {}
        self._umad_chain_enabled = False
        self._umad_gaze_enabled = True
        self._umad_chain_pending = []
        self._umad_gaze_pending = []
        self._umad_chain_pending_since = {}
        self._umad_gaze_pending_since = {}
        self._umad_chains = BlackHoleChains(lambda _actor: None)
        self._umad_gaze = CursedShriekPairs(slot_of=self._gaze_slot_of)
        self._umad_chain_flush_timer = SimpleNamespace(start=lambda: None)
        self._umad_gaze_flush_timer = SimpleNamespace(start=lambda: None)
        self._automark_pairs = StatusPairs([])
        self._automark_rules = []
        self._automark_active = {}
        self._automark_pending = []
        self._automark_cooldowns = {}
        self._automark_clear_on_loss = True
        self._automark_owners = {}

    def gain(self, actor, duration="60"):
        self._umad_gaze_line(["26", "ts", "15A7", "gaze", duration,
                              "E0000000", "", actor, "player"])

    def tell(self, timestamp="ts", vfx="462"):
        self._umad_gaze_line(["26", timestamp, "808", "vfx", "9999",
                              "E0000000", "", "40000001", "boss", vfx])


class AutomarkerPipelineTests(unittest.TestCase):
    def setUp(self):
        logs = tempfile.TemporaryDirectory()
        self.addCleanup(logs.cleanup)
        patcher = patch("nyaatriggers.drop_log._LOG_FILE", Path(logs.name) / "nyaatriggers.log")
        patcher.start()
        self.addCleanup(patcher.stop)

    def client(self, endpoint, *, roster=True, **kwargs):
        client = TelestoClient(uri=endpoint.url, enabled=True,
                               delay_base_ms=0, delay_plus_ms=0, **kwargs)
        self.addCleanup(client.stop)
        if roster:
            client._update_party_slots(json.dumps({"response": [
                {"actor": actor, "order": slot}
                for slot, actor in enumerate((A, B, C, D), 1)]}).encode())
        return client

    def drain(self, client, endpoint):
        self._probe_id = getattr(self, "_probe_id", 1_000_001) + 1
        message = party_members_message()
        message["id"] = self._probe_id
        client.start()
        self.assertTrue(wait_for(lambda: client._enqueue(message, delay=False, force=True)))
        self.assertTrue(wait_for(lambda: any(item["id"] == message["id"]
                                             for item in endpoint.requests)))

    def rule_host(self, client, status, fight="UMAD"):
        host = Host(client)
        host._umad_gaze_enabled = False
        host._current_fight_tag = fight
        host._automark_rules = [{"fight": fight, "status": status,
                                 "marker": "triangle", "scope": "any"}]
        host._automark_pairs = StatusPairs(status.split("+"))
        host._save_settings = lambda: None
        host._ws = SimpleNamespace(request_combatants_once=lambda: None)
        return host

    def rule_gain(self, host, status):
        for part in status.split("+"):
            host._automark_pairs.on_gain(part, A, time.monotonic())
            host._match_automark_rules(["26", "ts", part, "status", "60",
                                        "E0000000", "", A, "player"])

    def grand_cross_host(self, client, mechanic):
        status, count = (ACCELERATION_BOMB, 4) if mechanic == "bomb" else (FORKED_LIGHTNING, 2)
        host = Host(client)
        host._settings[f"umad_{mechanic}_enabled"] = True
        if mechanic == "lightning":
            controller = GrandCrossSpreads(
                markers={"spread1": "attack1", "spread2": "attack2"})
        else:
            controller = GrandCrossPairs(status, count,
                markers={f"{kind}{index}": f"attack{offset + index}"
                         for kind, offset in (("real", 0), ("fake", count))
                         for index in range(1, count + 1)})
        host._umad_grand_cross = {mechanic: controller}
        host._umad_grand_cross_pending = {mechanic: []}
        host._umad_grand_cross_pending_since = {mechanic: {}}
        host._umad_grand_cross_flush_timer = SimpleNamespace(start=lambda: None, stop=lambda: None)
        return host, status, (A, B, C, D)[:count]

    def grand_cross_wave(self, host, status, actors, duration=51):
        host._umad_grand_cross_line(["26", "tell", "808", "VFX", "9999",
                                    "E0000000", "", "40000001", "boss", "462"])
        for actor in actors:
            host._umad_grand_cross_line(["26", "gain", status, "status", str(duration),
                                        "40000001", "boss", actor, "player"])

    def test_older_mechanic_loss_cannot_clear_newer_local_mark(self):
        with Endpoint() as endpoint:
            client = self.client(endpoint)
            host = Host(client)
            host._dispatch_umad_chain_actions([("mark", A, "attack1")])
            self.drain(client, endpoint)
            host._dispatch_umad_gaze_actions([("mark", A, "ignore1")])
            host._dispatch_umad_chain_actions([("clear", A)])
            self.drain(client, endpoint)
            self.assertEqual(endpoint.commands, ["/mk attack1 <1>", "/mk ignore1 <1>"])
            host._dispatch_umad_gaze_actions([("clear", A)])
            self.drain(client, endpoint)
            self.assertEqual(endpoint.commands[-1], "/mk clear <1>")

    def test_disable_cleans_a_mark_with_an_unacknowledged_delivery(self):
        with Endpoint() as endpoint:
            client = self.client(endpoint)
            host = self.rule_host(client, "15A8")
            host._settings["telesto_uri"] = endpoint.url
            host._update_automark_status_label = lambda: None
            endpoint.stall = True
            client.start()
            self.rule_gain(host, "15A8")
            self.assertTrue(endpoint.entered.wait(2))
            host._settings["telesto_enabled"] = False
            host._apply_automark_state()
            endpoint.stall = False
            endpoint.release.set()
            self.drain(client, endpoint)
            self.assertEqual(endpoint.commands, ["/mk triangle <1>", "/mk clear <1>"])

    def test_mechanic_toggles_suspend_old_rule_retries_in_umad(self):
        for feature, status in (("gaze", "15A7"), ("chains", "644+BBC")):
            for fight in ("UMAD", "", "FRU"):
                with self.subTest(feature=feature, fight=fight), Endpoint() as endpoint:
                    client = self.client(endpoint, roster=False)
                    host = self.rule_host(client, status, fight)
                    self.rule_gain(host, status)
                    self.assertEqual(len(host._automark_pending), 1)
                    getattr(host, "_on_umad_gaze_toggled" if feature == "gaze"
                            else "_on_umad_chain_toggled")(True)
                    client._update_party_slots(b'{"response":[{"actor":"10000001","order":1}]}')
                    host._refresh_telesto_party()
                    self.drain(client, endpoint)
                    expected = ["/mk triangle <1>"] if fight == "FRU" else []
                    self.assertEqual(endpoint.commands, expected)
                    self.assertFalse(host._automark_pending)

    def test_expired_gaze_is_not_retried_when_party_slots_arrive(self):
        with Endpoint() as endpoint:
            client = self.client(endpoint, roster=False)
            host = Host(client)
            now = time.monotonic()
            with patch("nyaatriggers.ui.automarkers_tab.time.monotonic", return_value=now):
                host.tell()
                host.gain(A, "5")
                host.gain(B, "5")
            self.assertEqual(len(host._umad_gaze_pending), 2)
            client._update_party_slots(b'{"response":[{"actor":"10000001","order":1},'
                                      b'{"actor":"10000002","order":2}]}')
            with patch("nyaatriggers.ui.automarkers_tab.time.monotonic", return_value=now + 6):
                host._retry_umad_gaze_pending()
            self.drain(client, endpoint)
            self.assertEqual(endpoint.commands, [])
            self.assertFalse(host._umad_gaze_pending)

    def test_reordered_gaze_tell_and_duplicate_inputs_send_exactly_one_pair(self):
        with Endpoint() as endpoint:
            client = self.client(endpoint)
            host = Host(client)
            host.gain(B)
            host.gain(A)
            host.tell()
            host.tell()
            self.drain(client, endpoint)
            self.assertEqual(endpoint.commands, ["/mk ignore1 <1>", "/mk ignore2 <2>"])
            host.gain(A)
            host.gain(B)
            self.drain(client, endpoint)
            self.assertEqual(endpoint.commands, ["/mk ignore1 <1>", "/mk ignore2 <2>"])

    def test_expired_incomplete_gaze_cannot_reach_telesto_or_consume_a_wave(self):
        for tell_first in (True, False):
            with self.subTest(tell_first=tell_first), Endpoint() as endpoint:
                client = self.client(endpoint)
                host = Host(client)
                clock = [time.monotonic()]
                with patch("nyaatriggers.ui.automarkers_tab.time.monotonic", side_effect=lambda: clock[0]):
                    if tell_first:
                        host.tell("first")
                    host.gain(A, "1")
                    if not tell_first:
                        host.gain(B, "10")
                    clock[0] += 1.1
                    if tell_first:
                        host.gain(B, "10")
                    else:
                        host.tell("first")
                    self.drain(client, endpoint)
                    self.assertEqual(endpoint.commands, [])
                    self.assertEqual(host._umad_gaze._sets_done, 0)
                    host.tell("second", "461")
                    host.gain(C, "10")
                    self.drain(client, endpoint)
                self.assertEqual(endpoint.commands, ["/mk bind1 <2>", "/mk bind2 <3>"])

    def test_recorded_same_polarity_gaze_waves_and_losses_reach_exact_slots(self):
        case = json.loads((Path(__file__).parent / "fixtures/umad_gazes.json").read_text())[0]
        with Endpoint() as endpoint:
            client = self.client(endpoint)
            host = Host(client)
            start = time.monotonic()
            for now, raw in case["events"]:
                fields = raw.split("|")
                with patch("nyaatriggers.ui.automarkers_tab.time.monotonic", return_value=start + now):
                    host._on_umad_gaze_flush()
                    if fields[0] == "20":
                        host._umad_gaze_cast(fields)
                    else:
                        host._umad_gaze_line(fields)
                self.drain(client, endpoint)
            self.drain(client, endpoint)
            self.assertEqual(endpoint.commands, ["/mk bind1 <2>", "/mk bind2 <4>",
                                                 "/mk clear <2>", "/mk bind1 <1>",
                                                 "/mk clear <4>", "/mk clear <1>"])

    def test_chain_input_delays_duplicates_and_cleanse_order_reach_exact_slots(self):
        with Endpoint() as endpoint:
            client = self.client(endpoint)
            host = Host(client)
            host._umad_chain_enabled = True
            actors = [A, B, C, D, "10000011", "10000012", "10000021", "10000022"]
            roles = {actor: "dps" if index < 4 else "support"
                     for index, actor in enumerate(actors)}
            host._umad_chains = BlackHoleChains(roles.get)
            client._update_party_slots(json.dumps({"response": [
                {"actor": actor, "order": index + 1}
                for index, actor in enumerate(actors)]}).encode())
            now = time.monotonic()
            statuses = [(D, "644"), (actors[-1], "644")]
            statuses += [(actor, status) for actor, order in zip(actors, ("BBC", "BBD", "BBE", "BBC",
                                                                          "BBC", "BBD", "BBE", "BBD"))
                         for status in (order, "154E") if actor != A]
            for actor, status in statuses:
                with patch("nyaatriggers.ui.automarkers_tab.time.monotonic", return_value=now):
                    host._umad_chain_line(["26", "ts", status, "status", "60",
                                           "E0000000", "", actor, "player"])
            self.drain(client, endpoint)
            with patch("nyaatriggers.ui.automarkers_tab.time.monotonic", return_value=now + 1.2):
                host._on_umad_chain_flush()
            for status in ("BBC", "154E", "154E"):
                with patch("nyaatriggers.ui.automarkers_tab.time.monotonic", return_value=now + 2):
                    host._umad_chain_line(["26", "ts", status, "status", "60",
                                           "E0000000", "", A, "player"])
            self.drain(client, endpoint)
            for index, actor in enumerate((A, A, B, C)):
                with patch("nyaatriggers.ui.automarkers_tab.time.monotonic", return_value=now + 3 + index):
                    host._umad_chain_line(["30", "ts", "154E", "status", "0",
                                           "E0000000", "", actor, "player"])
                self.drain(client, endpoint)
            self.drain(client, endpoint)
            self.assertEqual(endpoint.commands, ["/mk attack2 <5>", "/mk attack3 <4>",
                                                 "/mk attack1 <1>", "/mk attack1 <2>",
                                                 "/mk attack1 <3>", "/mk clear <3>"])

    def test_chain_handoff_cancels_the_unattempted_finished_holder(self):
        with Endpoint() as endpoint:
            client = self.client(endpoint)
            host = Host(client)
            host._umad_chain_enabled = True
            host._umad_chains = BlackHoleChains({A: "dps", B: "dps", C: "dps"}.get,
                                               include_accretion=False)
            for actor, status in ((D, "644"), ("10000005", "644"),
                                  (A, "BBC"), (A, "154E"), (B, "BBD"), (B, "154E"),
                                  (C, "BBE"), (C, "154E")):
                host._umad_chain_line(["26", "ts", status, "Status", "120",
                                       "40000001", "Chaos", actor, "Player"])
            first = host._automark_deliveries[A][0].delivery
            host._umad_chain_line(["30", "ts", "154E", "Status", "0",
                                   "40000001", "Chaos", A, "Player"])
            self.assertTrue(first.cancelled)
            self.assertFalse(first.pending or first.attempted)
            self.drain(client, endpoint)
            self.assertEqual(endpoint.commands, ["/mk attack1 <2>"])

    def test_spread_handoff_posts_the_exact_short_then_long_party_slots(self):
        with Endpoint() as endpoint:
            client = self.client(endpoint)
            host, _status, _actors = self.grand_cross_host(client, "lightning")
            host._umad_grand_cross["lightning"].set_markers({"spread1": "ignore1", "spread2": "ignore2"})
            host._umad_grand_cross_line(["26", "first", "808", "VFX", "9999",
                                        "E0000000", "", "40000001", "boss", "462"])
            for actor in (A, B):
                host._umad_grand_cross_line(["26", "gain", FORKED_LIGHTNING, "status", "76",
                                            "40000001", "boss", actor, "player"])
            self.drain(client, endpoint)
            self.assertEqual(endpoint.commands, [])
            host._umad_grand_cross_line(["26", "second", "808", "VFX", "9999",
                                        "E0000000", "", "40000001", "boss", "461"])
            for actor in (C, D):
                host._umad_grand_cross_line(["26", "gain", COMPRESSED_WATER, "status", "36",
                                            "40000001", "boss", actor, "player"])
            self.drain(client, endpoint)
            self.assertEqual(endpoint.commands, ["/mk ignore1 <3>", "/mk ignore2 <4>"])
            for actor in (C, D):
                host._umad_grand_cross_line(["30", "loss", COMPRESSED_WATER, "status", "0",
                                            "40000001", "boss", actor, "player"])
                self.drain(client, endpoint)
                if actor == C:
                    self.assertEqual(endpoint.commands[-1:], ["/mk clear <3>"])
                    self.assertEqual(len(endpoint.commands), 3)
            self.assertEqual(endpoint.commands, ["/mk ignore1 <3>", "/mk ignore2 <4>",
                "/mk clear <3>", "/mk clear <4>", "/mk ignore1 <1>", "/mk ignore2 <2>"])
            for actor in (A, B):
                host._umad_grand_cross_line(["30", "loss", FORKED_LIGHTNING, "status", "0",
                                            "40000001", "boss", actor, "player"])
            self.drain(client, endpoint)
            self.assertEqual(endpoint.commands[-2:], ["/mk clear <1>", "/mk clear <2>"])

    def test_grand_cross_losses_cancel_marks_before_transport_attempts(self):
        for mechanic in ("bomb", "lightning"):
            with self.subTest(mechanic=mechanic), Endpoint() as endpoint:
                client = self.client(endpoint)
                host, status, actors = self.grand_cross_host(client, mechanic)
                entered, release = threading.Event(), threading.Event()

                def delay(_stopping):
                    entered.set()
                    release.wait(3)

                try:
                    with patch.object(client, "_sleep_command_delay", side_effect=delay):
                        self.grand_cross_wave(host, status, actors)
                        client.start()
                        self.assertTrue(entered.wait(2))
                        for actor in actors:
                            host._umad_grand_cross_line(["30", "loss", status, "status", "0",
                                                        "40000001", "boss", actor, "player"])
                        self.assertEqual(endpoint.commands, [])
                        self.assertTrue(all(not claim.delivery.pending
                                            for claims in host._automark_deliveries.values()
                                            for claim in claims))
                        release.set()
                        self.drain(client, endpoint)
                    self.assertEqual(endpoint.commands, [])
                    self.assertEqual(host._umad_grand_cross[mechanic].outstanding(), [])
                finally:
                    release.set()

    def test_grand_cross_expiry_or_reset_cancels_queued_transport(self):
        for mechanic in ("bomb", "lightning"):
            for boundary in ("expiry", "reset", "clear reset", "other duty"):
                with self.subTest(mechanic=mechanic, boundary=boundary), Endpoint() as endpoint:
                    client = self.client(endpoint)
                    host, status, actors = self.grand_cross_host(client, mechanic)
                    now = time.monotonic()
                    with patch("nyaatriggers.ui.automarkers_tab.time.monotonic", return_value=now):
                        self.grand_cross_wave(host, status, actors, duration=3)
                    if boundary == "expiry":
                        with patch("nyaatriggers.ui.automarkers_tab.time.monotonic", return_value=now + 3):
                            host._retry_umad_grand_cross_pending()
                    elif boundary == "other duty":
                        host._current_fight_tag = "FRU"
                        host._retry_umad_grand_cross_pending()
                    else:
                        host._umad_grand_cross_reset(clear_marks=boundary == "clear reset")
                    self.drain(client, endpoint)
                    self.assertEqual(endpoint.commands, [])
                    self.assertEqual(host._umad_grand_cross[mechanic].outstanding(), [])

    def test_raw_loss_cancels_unattempted_marks_with_auto_cleanse_disabled(self):
        for status in ("15AA", "15AA+15A7"):
            for self_target in (False, True):
                with self.subTest(status=status, self_target=self_target), Endpoint() as endpoint:
                    client = self.client(endpoint)
                    host = self.rule_host(client, status)
                    host._me_id = A if self_target else ""
                    host._automark_clear_on_loss = False
                    self.rule_gain(host, status)
                    delivery = host._automark_deliveries[A][-1].delivery
                    host._match_automark_unmark(["30", "loss", "FFFF", "status", "0",
                                               "E0000000", "", A, "player"])
                    self.assertFalse(delivery.cancelled)
                    host._match_automark_unmark(["30", "loss", "15AA", "status", "0",
                                               "E0000000", "", A, "player"])
                    self.drain(client, endpoint)
                    self.assertEqual(endpoint.commands, [])
                    self.assertTrue(delivery.cancelled)
                    self.assertFalse(host._automark_active)
                    self.assertFalse(host._automark_owners)
                    self.assertFalse(host._automark_cleanup)
                    self.assertFalse(host._automark_cooldowns)

    def test_gaze_and_rule_delivery_expiry_is_checked_before_delay_and_post(self):
        for feature in ("gaze", "rule"):
            for boundary in ("queued", "delay", "post"):
                with self.subTest(feature=feature, boundary=boundary), Endpoint() as endpoint:
                    client = self.client(endpoint)
                    host = Host(client) if feature == "gaze" else self.rule_host(client, "ABC")
                    now = time.monotonic()
                    clock = [now]
                    with patch("time.monotonic", side_effect=lambda: clock[0]):
                        if feature == "gaze":
                            host.tell()
                            host.gain(A, "3")
                            host.gain(B, "3")
                        else:
                            host._match_automark_rules(["26", "gain", "ABC", "status", "3",
                                                       "E0000000", "", A, "player"])
                        if boundary == "queued":
                            clock[0] = now + 3.1

                        def expire(_argument):
                            clock[0] = now + 3.1

                        post = client._post

                        def expire_before_post(message):
                            expire(message)
                            post(message)

                        with patch.object(client, "_sleep_command_delay",
                                          side_effect=expire if boundary == "delay" else None), \
                                patch.object(client, "_post",
                                             side_effect=expire_before_post if boundary == "post" else post):
                            while not client._queue.empty():
                                item = client._queue.get_nowait()
                                try:
                                    client._send_queued(item, client._stopping)
                                finally:
                                    client._finish_delivery(item)
                    self.assertEqual(endpoint.commands, [])
                    self.assertTrue(all(not claim.delivery.pending and not claim.delivery.current
                                        for claims in host._automark_deliveries.values() for claim in claims))

    def test_expired_unattempted_rule_releases_cooldown_for_a_fresh_gain(self):
        for boundary in ("queued", "finished"):
            for identity in ("party", "id", "name"):
                self_target = identity != "party"
                with self.subTest(boundary=boundary, identity=identity), Endpoint() as endpoint:
                    client = self.client(endpoint)
                    host = self.rule_host(client, "ABC")
                    host._me_id = A if identity == "id" else ""
                    host._me_name = "player" if identity == "name" else ""
                    clock = [time.monotonic()]
                    with patch("time.monotonic", side_effect=lambda: clock[0]):
                        fields = ["26", "gain", "ABC", "status", "1",
                                  "40000001", "boss", A, "player"]
                        host._match_automark_rules(fields)
                        expired = host._automark_deliveries[A][-1].delivery
                        clock[0] += 1.1
                        if boundary == "finished":
                            self.drain(client, endpoint)
                        self.assertFalse(expired.attempted)
                        fields[4] = "60"
                        host._match_automark_rules(fields)
                        self.drain(client, endpoint)
                        self.assertTrue(host._automark_deliveries[A][-1].delivery.attempted)
                        host._match_automark_rules(fields)
                        self.drain(client, endpoint)
                    target = "me" if self_target else "1"
                    self.assertEqual(endpoint.commands, [f"/mk triangle <{target}>"])

    def test_attempted_rule_retains_its_cooldown_after_http_failure(self):
        with Endpoint() as endpoint:
            endpoint.code = 400
            client = self.client(endpoint)
            host = self.rule_host(client, "ABC")
            clock = [time.monotonic()]
            with patch("time.monotonic", side_effect=lambda: clock[0]):
                fields = ["26", "gain", "ABC", "status", "1",
                          "40000001", "boss", A, "player"]
                host._match_automark_rules(fields)
                delivery = host._automark_deliveries[A][-1].delivery
                self.drain(client, endpoint)
                self.assertTrue(delivery.attempted)
                self.assertFalse(delivery.current)
                clock[0] += 1.1
                fields[4] = "60"
                host._match_automark_rules(fields)
                self.drain(client, endpoint)
            self.assertEqual(endpoint.commands, ["/mk triangle <1>"])

    def test_successful_roster_retry_starts_the_rule_cooldown(self):
        with Endpoint() as endpoint:
            client = self.client(endpoint, roster=False)
            host = self.rule_host(client, "ABC")
            clock = [time.monotonic()]
            with patch("time.monotonic", side_effect=lambda: clock[0]):
                fields = ["26", "gain", "ABC", "status", "60",
                          "40000001", "boss", A, "player"]
                host._match_automark_rules(fields)
                host._retry_automark_pending()
                self.assertEqual(len(host._automark_pending), 1)
                self.assertFalse(host._automark_cooldowns)
                clock[0] += 5
                client._update_party_slots(b'{"response":[{"actor":"10000001","order":1}]}')
                host._retry_automark_pending()
                self.assertFalse(host._automark_pending)
                self.assertEqual(host._automark_cooldowns, {("ABC", A, "triangle"): clock[0]})
                retried_at = clock[0]
                clock[0] = retried_at + .1
                host._match_automark_rules(fields)
                self.drain(client, endpoint)
                self.assertEqual(endpoint.commands, ["/mk triangle <1>"])
                clock[0] = retried_at + 3
                host._match_automark_rules(fields)
                self.drain(client, endpoint)
            self.assertEqual(endpoint.commands, ["/mk triangle <1>", "/mk triangle <1>"])

    def test_pending_cancel_between_delay_and_post_never_reaches_endpoint(self):
        with Endpoint() as endpoint:
            client = self.client(endpoint)
            delivery = MarkerDelivery(int(A, 16), "attack1")
            post = client._post

            def cancel_before_post(message):
                if message["type"] == "ExecuteCommand":
                    self.assertTrue(client.cancel_pending_mark(delivery))
                post(message)

            with patch.object(client, "_post", side_effect=cancel_before_post):
                self.assertTrue(client.mark_actor(A, "attack1", delivery=delivery))
                self.drain(client, endpoint)
            self.assertEqual(endpoint.commands, [])
            self.assertTrue(delivery.cancelled)
            self.assertFalse(delivery.pending)
            self.assertFalse(delivery.current)

    def test_chain_and_gaze_reset_cancel_only_unattempted_deliveries(self):
        for owner, method in (("chains", "chain"), ("gaze", "gaze")):
            for boundary in ("reset", "other duty"):
                for state in ("queued", "attempted", "delivered"):
                    with self.subTest(owner=owner, boundary=boundary, state=state), Endpoint() as endpoint:
                        client = self.client(endpoint)
                        host = Host(client)
                        host._settings["telesto_uri"] = endpoint.url
                        host._update_automark_status_label = lambda: None
                        host._current_fight_tag = ""
                        dispatch = getattr(host, f"_dispatch_umad_{method}_actions")
                        endpoint.stall = state == "attempted"
                        try:
                            dispatch([("mark", A, "triangle")])
                            delivery = host._automark_deliveries[A][-1].delivery
                            if state == "attempted":
                                client.start()
                                self.assertTrue(endpoint.entered.wait(2))
                            elif state == "delivered":
                                self.drain(client, endpoint)
                            if boundary == "other duty":
                                host._current_fight_tag = "FRU"
                                dispatch([])
                            else:
                                getattr(host, f"_umad_{method}_reset")()
                            self.assertEqual(delivery.cancelled, state == "queued")
                            endpoint.stall = False
                            endpoint.release.set()
                            self.drain(client, endpoint)
                            expected = [] if state == "queued" else ["/mk triangle <1>"]
                            self.assertEqual(endpoint.commands, expected)
                            host._settings["telesto_enabled"] = False
                            host._apply_automark_state()
                            self.drain(client, endpoint)
                            self.assertEqual(endpoint.commands,
                                             expected + (["/mk clear <1>"] if expected else []))
                        finally:
                            endpoint.stall = False
                            endpoint.release.set()

    def test_repeated_wipes_clear_rule_marks_once_before_new_pull_marks(self):
        with Endpoint() as endpoint:
            client = self.client(endpoint)
            host = OverlayHost([1000.0])
            host.prepare_zone()
            host._telesto_client = client
            host._clear_player = lambda actor: client.clear_actor(actor)
            host._automark_active = {"me": "15A8", B: "15A9"}
            host._automark_owners = {A: ("rule", "triangle"), B: ("rule", "circle")}
            host._automark_cooldowns = {("15A8", "me", "triangle"): time.monotonic()}
            client.mark_self("triangle")
            client.mark_actor(B, "circle")
            self.drain(client, endpoint)
            host.wipe()
            host.wipe()
            client.mark_actor(C, "cross")
            self.drain(client, endpoint)
            self.assertEqual(endpoint.commands, ["/mk triangle <me>", "/mk circle <2>",
                                                 "/mk clear <me>", "/mk clear <2>",
                                                 "/mk cross <3>"])
            self.assertFalse(host._automark_owners)
            self.assertFalse(host._automark_cooldowns)

    def test_actor_reset_discards_cleanup_targets_before_new_party(self):
        with Endpoint() as endpoint:
            client = self.client(endpoint)
            host = self.rule_host(client, "15A8")
            host._settings["telesto_uri"] = endpoint.url
            host._update_automark_status_label = lambda: None
            host._actor_jobs = {}
            self.rule_gain(host, "15A8")
            self.drain(client, endpoint)
            host._clear_actor_state()
            client._update_party_slots(b'{"response":[{"actor":"10000002","order":1},'
                                      b'{"actor":"10000001","order":2}]}')
            host._settings["telesto_enabled"] = False
            host._apply_automark_state()
            self.drain(client, endpoint)
            self.assertEqual(endpoint.commands, ["/mk triangle <1>"])

    def test_rejected_request_is_degraded_and_is_not_retried(self):
        with Endpoint() as endpoint:
            endpoint.code = 503
            client = self.client(endpoint)
            client.mark_actor(A, "attack1")
            self.drain(client, endpoint)
            self.assertTrue(wait_for(lambda: client.last_status() == (True, True)))
            self.assertEqual(endpoint.commands, ["/mk attack1 <1>"])

    def test_ambiguous_timeout_is_not_retried(self):
        with Endpoint() as endpoint:
            endpoint.stall = True
            client = self.client(endpoint, timeout=.15)
            client.start()
            client.mark_actor(A, "attack1")
            self.assertTrue(endpoint.entered.wait(2))
            self.assertTrue(wait_for(lambda: client.last_status() == (False, False)))
            endpoint.stall = False
            endpoint.release.set()
            self.drain(client, endpoint)
            self.assertEqual(endpoint.commands, ["/mk attack1 <1>"])

    def test_disabled_and_full_queue_requests_never_reach_endpoint(self):
        with Endpoint() as endpoint:
            client = self.client(endpoint, max_queue=1)
            client.set_enabled(False)
            self.assertFalse(client.mark_actor(A, "attack1"))
            client.set_enabled(True)
            self.assertTrue(client.mark_actor(B, "attack2"))
            self.assertFalse(client.mark_actor(A, "attack1"))
            client.start()
            self.assertTrue(wait_for(lambda: endpoint.commands == ["/mk attack2 <2>"]))

    def test_invalid_rule_marker_cannot_compete_with_native_umad(self):
        with Endpoint() as endpoint:
            client = self.client(endpoint)
            host = self.rule_host(client, "15A7")
            host._automark_rules[0]["marker"] = "attcak1"
            self.assertFalse(host._native_umad_owned_locally())
            self.rule_gain(host, "15A7")
            self.drain(client, endpoint)
            self.assertEqual(endpoint.commands, [])
            self.assertFalse(host._automark_pending)
            self.assertFalse(host._automark_owners)


class NativeUmadOwnershipTests(unittest.TestCase):
    def host(self, *, gaze=False, rules=()):
        host = AutomarkersTabMixin()
        host._settings = {"telesto_enabled": True, "telesto_uri": "http://127.0.0.1:45678/",
                          "umad_gaze_enabled": gaze}
        host._automark_rules = list(rules)
        host._automark_pending = []
        host.commands = []
        host._triggevent = SimpleNamespace(set_automark=lambda *args, **kwargs:
                                           host.commands.append((args, kwargs)))
        host._save_settings = lambda: None
        host._umad_gaze_reset = lambda **kwargs: None
        return host

    def test_local_umad_producers_select_one_native_pack_owner(self):
        cases = [
            (False, {}, True),
            (True, {}, False),
            (False, {"fight": "UMAD", "status": "15A7", "marker": ""}, True),
            (False, {"fight": "UMAD", "status": "15A7", "marker": "circle", "enabled": False}, True),
            (False, {"fight": "FRU", "status": "15A7", "marker": "circle"}, True),
            (False, {"fight": "UMAD", "status": "130C", "marker": "attack1"}, True),
            (False, {"fight": "UMAD", "status": "644+BBC", "marker": "attack1"}, True),
            (False, {"fight": "UMAD", "status": "15A7", "marker": "circle"}, False),
            (False, {"fight": "umad", "status": " 0x0015a8 ", "marker": "circle"}, False),
            (False, {"fight": "UMAD", "status": "0x15a9+0015aa", "marker": "circle"}, False),
            (False, {"fight": "UMAD", "status": "Cursed Shriek", "marker": "circle"}, False),
            (False, {"fight": "UMAD", "status": "forked lightning", "marker": "circle"}, False),
            (False, {"fight": "UMAD", "status": " Compressed Water ", "marker": "circle"}, False),
            (False, {"fight": "UMAD", "status": "White Wound", "marker": "circle"}, False),
            (False, {"fight": "UMAD", "status": "15AA", "marker": "circle"}, False),
            (False, {"fight": "UMAD", "status": "0566+1C6", "marker": "circle"}, False),
            (False, {"fight": "", "status": "15A9", "marker": "circle"}, False),
            (False, {"fight": "", "status": "Cursed Shriek", "marker": "ignore1"}, False),
            (False, {"fight": "UMAD", "status": "Cursed", "marker": "circle"}, True),
            (False, {"fight": "UMAD", "status": "15A7+644+BBC", "marker": "circle"}, True),
            (False, {"fight": "UMAD", "status": "15A7", "marker": "invalid"}, True),
            (False, {"fight": "UMAD", "status": "", "marker": "circle"}, True),
        ]
        for gaze, rule, native in cases:
            with self.subTest(gaze=gaze, rule=rule):
                host = self.host(gaze=gaze, rules=[rule] if rule else [])
                host._apply_native_automark_state()
                expected = [((True, host._settings["telesto_uri"]), {"native_umad": native})]
                if not native:
                    expected.insert(0, ((None,), {"native_umad": False}))
                self.assertEqual(host.commands, expected)

    def test_gaze_toggles_and_rule_edits_replay_native_owner_without_resetting_local_marks(self):
        host = self.host()
        host._automark_active = {A: "15A7"}
        host._on_umad_gaze_toggled(True)
        self.assertFalse(host.commands[-1][1]["native_umad"])
        self.assertEqual(host._automark_active, {A: "15A7"})
        host._on_umad_gaze_toggled(False)
        self.assertTrue(host.commands[-1][1]["native_umad"])
        host._automark_rules = [{"fight": "UMAD", "status": "15A9", "marker": "triangle"}]
        host._cancel_changed_rule_marks()
        self.assertFalse(host.commands[-1][1]["native_umad"])
        host._automark_rules = []
        host._cancel_changed_rule_marks()
        self.assertTrue(host.commands[-1][1]["native_umad"])
        self.assertEqual(host._automark_active, {A: "15A7"})


if __name__ == "__main__":
    unittest.main()
