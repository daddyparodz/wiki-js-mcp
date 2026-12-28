"""Offline regressions for the exact Wiki.js MCP tool implementation."""
import ast
import asyncio
import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import types
import unittest
from typing import Optional, List, Dict, Any, Union

SOURCE = Path(__file__).resolve().parents[1] / "src/wiki_mcp_server.py"


class Field:
    def __init__(self, name):
        self.name = name

    def __eq__(self, value):
        return self.name, value


class Mapping:
    file_path = Field("file_path")
    repository_root = Field("repository_root")
    page_id = Field("page_id")

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class Database:
    """Minimal query adapter over a real isolated SQLite fixture, not production."""
    columns = ["id", "file_path", "page_id", "relationship_type", "file_hash",
               "repository_root", "last_updated", "space_name"]

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("CREATE TABLE file_mappings (id INTEGER PRIMARY KEY, file_path TEXT UNIQUE, page_id INTEGER, relationship_type TEXT, file_hash TEXT, repository_root TEXT, last_updated TEXT, space_name TEXT)")
        self.pending = []

    def query(self, model):
        db = self
        class Query:
            def filter(self, *terms):
                self.terms = terms
                return self
            def first(self):
                clauses = " AND ".join(f"{key}=?" for key, _ in self.terms)
                row = db.conn.execute("SELECT * FROM file_mappings WHERE " + clauses, [value for _,value in self.terms]).fetchone()
                if not row:
                    return None
                obj = Mapping(**dict(row)); db.pending.append(obj); return obj
        return Query()

    def add(self, obj):
        self.pending.append(obj)

    def commit(self):
        for obj in self.pending:
            row = [getattr(obj, key, None) for key in self.columns[1:]]
            if getattr(obj, "id", None):
                self.conn.execute("UPDATE file_mappings SET " + ",".join(key+"=?" for key in self.columns[1:]) + " WHERE id=?", [*row,obj.id])
            else:
                self.conn.execute("INSERT INTO file_mappings ("+",".join(self.columns[1:])+") VALUES (?,?,?,?,?,?,?)",row)
        self.conn.commit(); self.pending.clear()

    def rows(self):
        return self.conn.execute("SELECT file_path,page_id,repository_root FROM file_mappings ORDER BY id").fetchall()


class Wiki:
    def __init__(self):
        self.calls = []
        self.page = {"id": 8, "path": "guide/start", "title": "Original", "content": "<p>Existing</p>",
                     "description": "d", "editor": "code", "contentType": "html", "scriptCss": ".a{color:red}",
                     "scriptJs": "console.log('old')", "isPrivate": True, "isPublished": True,
                     "locale": "it", "publishStartDate": "2026-01-01", "publishEndDate": "2027-01-01",
                     "updatedAt": "2026-12-01T10:00:00Z", "tags": [{"tag":"x"}]}

    async def authenticate(self):
        return True

    async def graphql_request(self, query, variables=None):
        variables = variables or {}
        self.calls.append((query, variables))
        if "search(" in query:
            return {"data":{"pages":{"search":{"results":[
                {"id":"1","title":"A","description":"", "path":"guide/a", "locale":"it"},
                {"id":"2","title":"B","description":"", "path":"guide-other/b", "locale":"it"},
                {"id":"3","title":"C","description":"", "path":"guide/c", "locale":"en"}], "totalHits":3}}}}
        if "update(" in query:
            self.page.update(variables)
            return {"data":{"pages":{"update":{"responseResult":{"succeeded":True},"page":self.page}}}}
        if "single(" in query:
            return {"data":{"pages":{"single":dict(self.page)}}}
        if "list(" in query or "list {" in query:
            return {"data":{"pages":{"list":[{"id":7,"path":"guide","title":"Guide","locale":"it"}]}}}
        raise AssertionError(query)


def functions(db, wiki):
    # Load exact function bodies, bypassing only module-startup credentials, logging and ORM setup.
    tree = ast.parse(SOURCE.read_text())
    names = {"get_file_hash", "find_repository_root", "wikijs_search_pages", "wikijs_list_spaces",
             "wikijs_update_page", "wikijs_get_page", "wikijs_link_file_to_page", "wikijs_sync_file_docs",
             "_mapping_identity", "_find_file_mapping", "_space_scope", "_update_page",
             "_append_recent_change"}
    nodes=[]
    for node in tree.body:
        if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)) and node.name in names:
            node.decorator_list=[]
            nodes.append(node)
    env = dict(os=os,Path=Path,datetime=datetime,hashlib=hashlib,json=json,re=re,
               asyncio=asyncio,Optional=Optional,List=List,Dict=Dict,Any=Any,Union=Union,
               logger=logging.getLogger(__name__),wikijs=wiki,FileMapping=Mapping,get_db=lambda:db,
               _page_sync_locks={})
    exec(compile(ast.Module(body=nodes,type_ignores=[]),str(SOURCE),"exec"),env)
    return env


class WikiRegression(unittest.IsolatedAsyncioTestCase):
    async def test_space_search_uses_exact_path_and_locale(self):
        wiki=Wiki(); env=functions(Database(),wiki)
        result=json.loads(await env["wikijs_search_pages"]("guide","it:guide"))
        self.assertEqual([x["pageId"] for x in result["results"]],["1"])
        self.assertEqual(wiki.calls[-1][1]["path"],"guide")
        self.assertEqual(wiki.calls[-1][1]["locale"],"it")
        self.assertEqual(result["total"],1)

    async def test_update_preserves_editor_scripts_and_publish_dates(self):
        wiki=Wiki(); env=functions(Database(),wiki)
        result=json.loads(await env["wikijs_update_page"](8,title="New title"))
        self.assertNotIn("error",result)
        sent=wiki.calls[-1][1]
        for field in ("editor","scriptCss","scriptJs","publishStartDate","publishEndDate"):
            self.assertEqual(sent[field], {"editor":"code","scriptCss":".a{color:red}","scriptJs":"console.log('old')","publishStartDate":"2026-01-01","publishEndDate":"2027-01-01"}[field])
        self.assertEqual(sent["content"],"<p>Existing</p>")

    async def test_same_relative_filename_in_different_repositories_does_not_collide(self):
        db=Database(); env=functions(db,Wiki()); cwd=os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as temp:
                roots=[Path(temp)/name for name in ("repo-a","repo-b")]
                for i,root in enumerate(roots):
                    root.mkdir(); (root/".git").mkdir(); (root/"README.md").write_text(str(i))
                    os.chdir(root)
                    result=json.loads(await env["wikijs_link_file_to_page"]("README.md",101+i))
                    self.assertTrue(result["linked"])
                rows=db.rows()
                self.assertEqual(len(rows),2)
                self.assertEqual([row["page_id"] for row in rows],[101,102])
                self.assertEqual([row["repository_root"] for row in rows],[str(r) for r in roots])
        finally:
            os.chdir(cwd)



    async def test_unscoped_search_preserves_results_in_multiple_locales(self):
        wiki=Wiki(); env=functions(Database(),wiki)
        result=json.loads(await env["wikijs_search_pages"]("guide"))
        self.assertEqual({x["locale"] for x in result["results"]},{"it","en"})
        self.assertIsNone(wiki.calls[-1][1]["locale"])

    async def test_legacy_mapping_rejects_different_root_and_relinks_same_bytes(self):
        db=Database(); wiki=Wiki(); env=functions(db,wiki); cwd=os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as temp:
                roots=[Path(temp)/name for name in ("repo-a","repo-b")]
                for root in roots:
                    root.mkdir(); (root/".git").mkdir(); (root/"README.md").write_text("same bytes")
                digest=hashlib.sha256(b"same bytes").hexdigest()
                db.add(Mapping(file_path="README.md",page_id=101,relationship_type="documents",
                               repository_root=str(roots[0]),file_hash=digest))
                db.commit()
                os.chdir(roots[1])
                result=json.loads(await env["wikijs_sync_file_docs"]("README.md","not our page"))
                self.assertIn("error",result); self.assertEqual(wiki.calls,[])
                os.chdir(roots[0])
                result=json.loads(await env["wikijs_link_file_to_page"]("README.md",101))
                self.assertTrue(result["linked"])
                self.assertEqual(len(db.rows()),1)
                self.assertEqual(db.rows()[0]["file_path"],str(roots[0]/"README.md"))
        finally:
            os.chdir(cwd)

    async def test_sync_inserts_in_existing_heading_and_keeps_other_section(self):
        db=Database();wiki=Wiki();env=functions(db,wiki);cwd=os.getcwd()
        wiki.page.update({"content":"# Title\n\n## Recent Changes\n\nEarlier  \n\n## Another\nKeep this exactly.\n",
                          "editor":"markdown","contentType":"markdown"})
        try:
            with tempfile.TemporaryDirectory() as temp:
                root=Path(temp); (root/".git").mkdir(); (root/"README.md").write_text("sample")
                os.chdir(root)
                await env["wikijs_link_file_to_page"]("README.md",8)
                result=json.loads(await env["wikijs_sync_file_docs"]("README.md","new note"))
                self.assertTrue(result["updated"])
                content=wiki.page["content"]
                self.assertEqual(content.count("## Recent Changes"),1)
                self.assertIn("Earlier  \n",content)
                self.assertLess(content.index("new note"),content.index("## Another"))
                self.assertTrue(content.endswith("## Another\nKeep this exactly.\n"))
        finally:
            os.chdir(cwd)

    async def test_missing_formatting_metadata_does_not_mutate(self):
        wiki=Wiki();wiki.page.pop("scriptJs");env=functions(Database(),wiki)
        result=json.loads(await env["wikijs_update_page"](8,title="New title"))
        self.assertIn("error",result)
        self.assertFalse(any("update(" in query for query,_ in wiki.calls))


if __name__ == "__main__":
    unittest.main()
