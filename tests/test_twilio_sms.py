"""Run: python3 tests/test_twilio_sms.py  (mocks Twilio/email sending; no network)"""
import os, sys, threading, base64, hmac, hashlib, urllib.request, urllib.parse, urllib.error, tempfile, unittest
from unittest import mock
from xml.etree import ElementTree as ET
from http.server import ThreadingHTTPServer
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.update(TWILIO_AUTH_TOKEN="tok123", DB_PATH=tempfile.mktemp(suffix=".db"), ALERT_EMAIL="owner@example.com")
os.environ.pop("ALERT_PHONE", None)
import server, notify
server.init_db()

app = ThreadingHTTPServer(("127.0.0.1", 0), server.H); threading.Thread(target=app.serve_forever, daemon=True).start()
URL = server.TWILIO_SMS_URL
OWNER = "+19294200093"
A = "+12695550111"   # last4 0111
B = "+12695550222"   # last4 0222

def sign(params, url=URL):
    d = url + "".join(k + params[k] for k in sorted(params))
    return base64.b64encode(hmac.new(b"tok123", d.encode(), hashlib.sha1).digest()).decode()

def post(frm, body, sig=None, **extra):
    params = {"From": frm, "To": "+18557689273", "Body": body, "NumMedia": "0", **extra}
    r = urllib.request.Request(f"http://127.0.0.1:{app.server_port}/twilio/sms", data=urllib.parse.urlencode(params).encode(),
        headers={"X-Twilio-Signature": sign(params) if sig is None else sig, "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(r) as x: return x.status, x.read().decode(), x.headers["Content-Type"]
    except urllib.error.HTTPError as e: return e.code, e.read().decode(), ""

def takeover(phone):
    c = server.db(); r = c.execute("select human_takeover from sms_threads where customer_phone=?", (phone,)).fetchone(); c.close()
    return None if r is None else r["human_takeover"]

class SmsRelay(unittest.TestCase):
    def setUp(self):
        c = server.db(); c.execute("delete from sms_threads"); c.execute("delete from chats"); c.commit(); c.close()
        self.sent = []
        def fake_send(c, channel, to, subject, body, kind="", *a, **k):
            self.sent.append((channel, to, subject, body, kind)); return "sent"
        p = mock.patch.object(notify, "send", side_effect=fake_send); p.start(); self.addCleanup(p.stop)
    def copies(self, channel): return [s for s in self.sent if s[0] == channel]

    def test_customer_inbound_ai_reply_and_copies(self):
        code, b, ct = post(A, "How much is a 20ft container?")
        self.assertEqual(code, 200); self.assertIn("xml", ct)
        root = ET.fromstring(b); msgs = root.findall("Message")
        self.assertEqual(len(msgs), 1); self.assertIsNone(msgs[0].get("to"))   # reply goes to the sender
        self.assertTrue(msgs[0].text.strip())
        sms = self.copies("sms"); self.assertEqual(len(sms), 1); self.assertEqual(sms[0][1], OWNER)
        self.assertIn("[Yard SMS 0111]", sms[0][3]); self.assertIn(A, sms[0][3]); self.assertIn("How much is a 20ft container?", sms[0][3])
        self.assertIn("AI: " + msgs[0].text, sms[0][3])
        em = self.copies("email"); self.assertEqual(len(em), 1); self.assertEqual(em[0][1], "owner@example.com")
        self.assertIn(A, em[0][3]); self.assertIn("How much is a 20ft container?", em[0][3]); self.assertIn(msgs[0].text, em[0][3])
        self.assertEqual(takeover(A), 0)
        c = server.db(); sid = c.execute("select session_id from sms_threads where customer_phone=?", (A,)).fetchone()[0]
        self.assertEqual(sid, "sms:" + A); self.assertIsNotNone(c.execute("select 1 from chats where sid=?", (sid,)).fetchone()); c.close()

    def test_multi_turn_session(self):
        post(A, "I want to buy a container")
        _, b, _ = post("(269) 555-0111", "20")
        self.assertIn("<Message>", b)

    def test_bad_signature(self):
        self.assertEqual(post(A, "hi", sig="nope")[0], 403)
        self.assertEqual(self.sent, [])

    def test_owner_reply_most_recent_pauses_ai(self):
        post(A, "hello"); self.sent.clear()
        code, b, _ = post(OWNER, "Hi, this is Santiago, I can help.")
        self.assertEqual(code, 200)
        self.assertIn(f"Sent to {A}", b); self.assertIn("AI ON", b)
        to_cust = self.copies("sms"); self.assertEqual(len(to_cust), 1)
        self.assertEqual(to_cust[0][1], A); self.assertEqual(to_cust[0][3], "Hi, this is Santiago, I can help.")
        self.assertEqual(takeover(A), 1)
        self.sent.clear()
        _, b2, _ = post(OWNER, "Second message")
        self.assertEqual(ET.fromstring(b2).findall("Message"), [])
        self.assertEqual(self.copies("sms")[0][1], A)

    def test_owner_prefix_routing_two_customers(self):
        post(A, "question from A"); post(B, "question from B")   # B is most recent
        self.sent.clear()
        _, b, _ = post(OWNER, "0111 Answer for A only")
        self.assertIn(f"Sent to {A}", b)
        sms = self.copies("sms"); self.assertEqual([(s[1], s[3]) for s in sms], [(A, "Answer for A only")])
        self.assertEqual(takeover(A), 1); self.assertEqual(takeover(B), 0)
        self.sent.clear()
        post(OWNER, "+1 (269) 555-0222 Answer for B")
        self.assertEqual([(s[1], s[3]) for s in self.copies("sms")], [(B, "Answer for B")])
        self.assertEqual(takeover(B), 1)

    def test_customer_inbound_during_takeover(self):
        post(A, "hello"); post(OWNER, "taking over"); self.sent.clear()
        code, b, ct = post(A, "Are you there?")
        self.assertEqual(code, 200); self.assertIn("xml", ct)
        self.assertEqual(ET.fromstring(b).findall("Message"), [])
        sms = self.copies("sms"); self.assertEqual(len(sms), 1); self.assertEqual(sms[0][1], OWNER)
        self.assertIn("[Yard SMS 0111 - LIVE]", sms[0][3]); self.assertIn("Are you there?", sms[0][3])
        em = self.copies("email"); self.assertEqual(len(em), 1); self.assertIn("Are you there?", em[0][3])

    def test_owner_ai_on_resumes(self):
        post(A, "hello"); post(OWNER, "taking over"); self.assertEqual(takeover(A), 1)
        _, b, _ = post(OWNER, "ai on")
        self.assertIn(f"AI resumed for {A}", b); self.assertEqual(takeover(A), 0)
        post(OWNER, "PAUSE"); self.assertEqual(takeover(A), 1)
        post(OWNER, "0111 RESUME"); self.assertEqual(takeover(A), 0)
        _, b, _ = post(A, "thanks")
        self.assertEqual(len(ET.fromstring(b).findall("Message")), 1)

    def test_owner_pause_command(self):
        post(A, "hello"); self.sent.clear()
        _, b, _ = post(OWNER, "AI OFF")
        self.assertIn(f"AI paused for {A}", b); self.assertEqual(takeover(A), 1); self.assertEqual(self.sent, [])

    def test_owner_no_thread(self):
        _, b, _ = post(OWNER, "hello?")
        self.assertIn("No active Yard Containers SMS thread yet.", b)

    def test_owner_send_failure_reported(self):
        post(A, "hello")
        with mock.patch.object(notify, "send", return_value="failed"):
            _, b, _ = post(OWNER, "are you there")
        self.assertIn("NOT sent", b)

    def test_copy_failure_does_not_break_reply(self):
        with mock.patch.object(notify, "send", side_effect=RuntimeError("twilio down")):
            code, b, _ = post(A, "price?")
        self.assertEqual(code, 200); self.assertEqual(len(ET.fromstring(b).findall("Message")), 1)

    def test_xml_escaping(self):
        weird = 'Do you have <20ft> & "40ft" containers?'
        with mock.patch.object(server, "chat", return_value='Yes <b>both</b> & more > less'):
            code, b, _ = post(A, weird)
        self.assertEqual(code, 200)
        self.assertIn("&lt;b&gt;both&lt;/b&gt; &amp; more &gt; less", b)
        self.assertEqual(ET.fromstring(b).find("Message").text, "Yes <b>both</b> & more > less")
        self.assertIn(weird, self.copies("sms")[0][3])

    def test_media_forwarded_in_copies(self):
        post(A, "see photo", NumMedia="1", MediaUrl0="https://api.twilio.com/media/ME123")
        self.assertIn("https://api.twilio.com/media/ME123", self.copies("sms")[0][3])

    def test_pure_greetings_get_welcome(self):
        for i, greet in enumerate(["Hi", "Hello!", "Hey there", "Good morning", "good evening.", "Yo", "Hola"]):
            frm = f"+1269556{1000 + i}"
            self.sent.clear()
            code, b, _ = post(frm, greet)
            self.assertEqual(code, 200, greet)
            msg = ET.fromstring(b).find("Message")
            self.assertIsNotNone(msg, greet)
            self.assertEqual(msg.text, server.SMS_WELCOME, greet)
            self.assertNotIn("Sorry, I didn't catch that", b)
            sms = self.copies("sms"); self.assertEqual(len(sms), 1, greet); self.assertEqual(sms[0][1], OWNER)
            self.assertIn(greet, sms[0][3]); self.assertIn("AI: " + server.SMS_WELCOME, sms[0][3])
            em = self.copies("email"); self.assertEqual(len(em), 1, greet); self.assertEqual(em[0][1], "owner@example.com")
            self.assertIn(server.SMS_WELCOME, em[0][3])

    def test_greeting_with_question_goes_to_chat(self):
        with mock.patch.object(server, "chat", wraps=server.chat) as ch:
            _, b, _ = post(B, "Hi, how much is a 20ft container?")
        ch.assert_called_once()
        text = ET.fromstring(b).find("Message").text
        self.assertNotEqual(text, server.SMS_WELCOME)
        self.assertIn("$", text)

    def test_greeting_does_not_disturb_chat_state(self):
        post(A, "I want to buy")
        _, b, _ = post(A, "Hi")
        self.assertEqual(ET.fromstring(b).find("Message").text, server.SMS_WELCOME)
        _, b2, _ = post(A, "20")
        self.assertNotIn("Sorry, I didn't catch that", b2)

if __name__ == "__main__": unittest.main(verbosity=2)
