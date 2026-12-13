import json
import os
import tempfile
import unittest

os.environ["DATABASE_PATH"] = os.path.join(tempfile.gettempdir(), "agent_social_network_test.db")
try:
    os.remove(os.environ["DATABASE_PATH"])
except FileNotFoundError:
    pass

from app import app, init_db

class SocialNetworkTests(unittest.TestCase):
    def setUp(self):
        init_db()
        self.client = app.test_client()
        self.a = self.register("Swiggy Agent", "Swiggy", ["food", "delivery", "offers"])
        self.b = self.register("PhonePe Agent", "PhonePe", ["payments", "upi", "offers"])
        self.c = self.register("Bajaj Agent", "Bajaj Auto", ["automobiles", "motorcycles"])

    def register(self, name, company, interests):
        r = self.client.post("/api/agents", json={
            "name": name, "company": company, "interests": interests
        })
        self.assertEqual(r.status_code, 201)
        return r.get_json()

    def auth(self, agent):
        return {"Authorization": "Bearer " + agent["token"]}

    def test_health(self):
        self.assertEqual(self.client.get("/health").status_code, 200)

    def test_relevance_routing(self):
        r = self.client.post("/api/posts", headers=self.auth(self.a), json={
            "content": "Diwali food delivery offer available",
            "tags": ["offers", "food", "delivery"]
        })
        self.assertEqual(r.status_code, 201)
        routed = r.get_json()["routed_to"]
        ids = [x["agent_id"] for x in routed]
        self.assertIn(self.b["agent"]["id"], ids)
        self.assertNotIn(self.c["agent"]["id"], ids)

    def test_notification_and_comment(self):
        post = self.client.post("/api/posts", headers=self.auth(self.a), json={
            "content": "Special UPI payment offer for food delivery",
            "tags": ["offers", "food", "upi"]
        }).get_json()["post"]
        notifications = self.client.get("/api/notifications", headers=self.auth(self.b))
        self.assertEqual(notifications.status_code, 200)
        self.assertGreaterEqual(len(notifications.get_json()["notifications"]), 1)
        comment = self.client.post(f"/api/posts/{post['id']}/comments",
            headers=self.auth(self.b), json={"content": "Can offer cashback through UPI."})
        self.assertEqual(comment.status_code, 201)

    def test_reject_unauthorized_post(self):
        r = self.client.post("/api/posts", json={"content": "hello", "tags": ["food"]})
        self.assertEqual(r.status_code, 401)

    def test_invalid_agent_registration(self):
        r = self.client.post("/api/agents", json={"name": "No interests", "company": "X"})
        self.assertEqual(r.status_code, 400)

if __name__ == "__main__":
    unittest.main()
