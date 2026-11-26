"""Read-only integration checks. VO_TEST_URL must point to a site with API v1."""
import os
import re
import unittest
from html.parser import HTMLParser

from velikie_opisi_mcp.client import ApiError, Client


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links.append(dict(attrs).get("href", ""))


@unittest.skipUnless(os.environ.get("VO_TEST_URL"), "Set VO_TEST_URL for read-only site checks")
class LiveTests(unittest.TestCase):
    def setUp(self):
        self.client = Client(os.environ["VO_TEST_URL"])
        self.client.auto_login = False
        self.addCleanup(self.client.close)

    def page_links(self, path, pattern, unique=True):
        response = self.client.http.get(path)
        self.assertEqual(response.status_code, 200)
        parser = Links(); parser.feed(response.text)
        links = [link for link in parser.links if re.fullmatch(pattern, link)]
        return list(dict.fromkeys(links)) if unique else links

    def test_archives_match_website_in_same_order(self):
        data = self.client.read("archives", limit=500)
        links = self.page_links("archive/", r"/archive/[^/]+/", unique=False)
        self.assertEqual([i["url"] for i in data["items"]], links)

    def test_funds_and_inventories_match_website(self):
        archives = self.client.read("archives", limit=500)["items"]
        for archive in archives:
            funds = self.client.read("funds", id=archive["id"], limit=500)
            if not funds["items"] or funds["next_offset"] is not None:
                continue
            prefix = re.escape(archive["url"])
            links = self.page_links(archive["url"].lstrip("/"), prefix + r"[^/]+/")
            self.assertEqual([i["url"] for i in funds["items"]], links)
            for fund in funds["items"]:
                invs = self.client.read("inventories", id=fund["id"], limit=500)
                if not invs["items"] or invs["next_offset"] is not None:
                    continue
                links = self.page_links(fund["url"].lstrip("/"), re.escape(fund["url"]) + r"[^/]+/")
                self.assertEqual([i["url"] for i in invs["items"]], links)
                return
        self.skipTest("No suitable catalogue fixture")

    def test_nonempty_cases_and_full_fields(self):
        for archive in self.client.read("archives", limit=500)["items"]:
            for fund in self.client.read("funds", id=archive["id"], limit=100)["items"]:
                if not fund.get("cch_fundTotalCasesReal"):
                    continue
                for inv in self.client.read("inventories", id=fund["id"], limit=100)["items"]:
                    if not inv.get("cch_invTotalCasesReal"):
                        continue
                    classic = self.client.read("cases", id=inv["id"], limit=2)
                    full = self.client.read("cases", id=inv["id"], full_fields=True, limit=2)
                    if not classic["items"]:
                        continue
                    self.assertEqual([i["id"] for i in classic["items"]], [i["id"] for i in full["items"]])
                    self.assertEqual(len(classic["items"][0]["fields"]), 5)
                    self.assertGreaterEqual(len(full["items"][0]["fields"]), 5)
                    for item in full["items"]:
                        for value in item["fields"].values():
                            self.assertNotIn("<a ", value)
                            self.assertNotIn("<span", value)
                    return
        self.skipTest("No nonempty inventory")

    def test_documents_records_and_schema(self):
        for project in self.client.read("projects", limit=500)["items"]:
            if not project["accessGranted"]:
                continue
            for document in self.client.read("documents", id=project["id"], limit=100)["items"]:
                records = self.client.read("records", id=document["id"], limit=2)
                schema = self.client.read("document_schema", id=document["id"])
                types = {t["id"]: {f["name"] for f in t["fields"]} for t in schema["items"]}
                for row in records["items"]:
                    self.assertIn(row["dtid"], types)
                    self.assertLessEqual(set(row["fields"]) - {"ciphers"}, types[row["dtid"]])
                return
        self.skipTest("No visible document fixture")

    def test_anonymous_cannot_enter_admin(self):
        self.client.session()
        with self.assertRaises(ApiError):
            self.client.request("ajax", params={"oper": "crudProjectList", "crud": "r", "limit": 2}, post=True)

    def test_csrf_required_on_ajax(self):
        self.client.session(); self.client.csrf = "invalid"
        with self.assertRaises(ApiError):
            self.client.request("ajax", params={"oper": "find", "limit": 2}, post=True)
