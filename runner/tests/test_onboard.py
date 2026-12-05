import unittest
from unittest.mock import Mock


class Channel(unittest.TestCase):
    def test_public_collision_no_writes(self):
        from runner.onboard import Blocked, channel

        responses = {
            "users/me": {"id": "bot", "roles": "system_user"},
            "teams/name/team": {"id": "t"},
            "teams/t/channels/name/proj": {"id": "ch", "type": "O", "team_id": "t", "name": "proj"},
        }

        def api(method, path, body=None):
            self.assertEqual("GET", method)
            return responses[path]

        with self.assertRaisesRegex(Blocked, "приватный"):
            channel(
                api,
                "team",
                "proj",
                "client",
                "dev",
                "org/repo",
                "https://github.com/users/org/projects/1",
            )


class Access(unittest.TestCase):
    def test_wrong_developer_cannot_start_pilot(self):
        from runner.onboard import Blocked, access

        customer, developer = Mock(), Mock()
        customer.return_value = {"login": "client"}
        developer.return_value = {"login": "admin"}
        with self.assertRaisesRegex(Blocked, "developer.*owner/repo.*owner"):
            access(
                "owner/repo", "PVT_test", "boardowner", "client", "dev", customer, developer, True
            )
        self.assertEqual([x.args for x in developer.call_args_list], [("GET", "user")])
