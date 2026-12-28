"""The view of the central graph in Neo4j. The tests with a server run when NEURALMESH_TEST_NEO4J_URL names one, for
example the one of scripts/neo4j_local.sh. They write entries with the label MeshEntity and delete them at the end."""
from __future__ import annotations

import os
import time

import pytest

from services import neo4j_view
from services.neo4j_view import Neo4jView, entries
from tests.mesh_harness import build_mesh
from tests.test_courses import CHUNKING, COURSE, FIRST, SLIDE_TEXT, mesh, the_course  # noqa: F401 - mesh is a fixture

URL = os.getenv("NEURALMESH_TEST_NEO4J_URL", "")
with_server = pytest.mark.skipif(not URL, reason="NEURALMESH_TEST_NEO4J_URL is not set")


def test_the_view_holds_live_entries_and_links_and_no_text(mesh):  # noqa: F811
    mesh.send(the_course())
    nodes, links = entries(mesh.graph.graph)
    g = mesh.graph.graph
    live = {n for n, d in g.nodes(data=True) if not d.get("retired") and d.get("type") != "Unknown"}
    assert set(nodes) == live and nodes[CHUNKING][0] == "Session" and nodes[CHUNKING][1]["name"] == "Cut documents into pieces"
    assert {(k, a, b) for k, a, b, _ in links.values()} >= {("COMES_AFTER", CHUNKING, FIRST), ("PART_OF_COURSE", CHUNKING, COURSE)}
    told = str((nodes, links))
    assert not [t for t in SLIDE_TEXT if t in told]
    mesh.send(withdraw=["zensar.course-208"])
    nodes, links = entries(mesh.graph.graph)
    assert COURSE not in nodes and not [i for i in links if "course-208" in i]


def test_without_an_address_or_without_a_server_nothing_else_changes(monkeypatch, capsys):
    _, _, graph = build_mesh()
    monkeypatch.delenv("NEURALMESH_NEO4J_URL", raising=False)
    assert neo4j_view.start(graph) is None and graph.after_rebuild is None
    monkeypatch.setenv("NEURALMESH_NEO4J_URL", "not an address")
    assert neo4j_view.start(graph) is None
    monkeypatch.setenv("NEURALMESH_NEO4J_URL", "bolt://127.0.0.1:1")  # nobody listens there
    monkeypatch.setattr(neo4j_view, "RETRY_SECONDS", 0.05)
    view = neo4j_view.start(graph)
    try:
        started = time.perf_counter()
        graph.rebuild()
        assert time.perf_counter() - started < 5
        for _ in range(100):
            if view._down:
                break
            time.sleep(0.05)
        time.sleep(0.4)  # several tries, one line
        assert view._down and capsys.readouterr().out.count("neo4j_view.not_written") == 1
    finally:
        view.stop()


@pytest.fixture
def server():
    from neo4j import GraphDatabase
    driver = GraphDatabase.driver(URL)
    driver.execute_query("MATCH (n:MeshEntity) DETACH DELETE n")
    driver.execute_query("MATCH (n:OtherProject) DETACH DELETE n")
    driver.execute_query("CREATE (:OtherProject {id: 'zensar:course-208'})-[:OWNS {id: 'x'}]->(:OtherProject {id: 'y'})")
    yield driver
    driver.execute_query("MATCH (n) WHERE n:MeshEntity OR n:OtherProject DETACH DELETE n")
    driver.close()


def _same(view, driver, graph) -> bool:
    nodes, links = entries(graph.graph)
    count = lambda q: driver.execute_query(q).records[0][0]  # noqa: E731
    return (count("MATCH (n:MeshEntity) RETURN count(n)"), count("MATCH (:MeshEntity)-[r]->(:MeshEntity) RETURN count(r)")) == (len(nodes), len(links))


ASK = """MATCH (t:Topic {name: 'Chunking'})<-[:TEACHES]-(s:Session)-[:PART_OF_COURSE]->(c:Course) OPTIONAL MATCH (s)-[:COMES_AFTER*]->(b:Session)
RETURN c.name AS course, s.position AS position, collect(b.name) AS first"""


@with_server
def test_the_view_follows_every_change_and_leaves_other_data_alone(mesh, server):  # noqa: F811
    view = Neo4jView(mesh.graph, URL)
    first = view.sync()
    assert first["written"] == first["entities"] + first["links"] and _same(view, server, mesh.graph)
    assert view.sync()["written"] == view.sync()["deleted"] == 0
    mesh.send(the_course())
    loaded = view.sync()
    assert loaded["deleted"] == 0 and 0 < loaded["written"] < 60 and _same(view, server, mesh.graph)
    assert [r.data() for r in server.execute_query(ASK).records] == [
        {"course": "Answers From Your Own Documents With RAG", "position": 2, "first": ["What a RAG system does"]}]
    changed = the_course()
    changed["entities"][0]["label"] = "Answers with RAG"
    changed["entities"][2]["properties"]["teaches"][0] = "Splitting"
    mesh.send(changed)
    assert view.sync()["written"] > 0 and _same(view, server, mesh.graph)
    assert server.execute_query("MATCH (c:Course) RETURN c.name").records[0][0] == "Answers with RAG" and not server.execute_query(ASK).records
    mesh.send(withdraw=["zensar.course-208"])
    view.sync()
    assert _same(view, server, mesh.graph) and not server.execute_query("MATCH (n:MeshEntity) WHERE n.id CONTAINS 'course-208' RETURN n").records
    assert server.execute_query("MATCH (:OtherProject)-[r:OWNS]->(:OtherProject) RETURN count(r)").records[0][0] == 1
    view._driver.close()


@with_server
def test_the_thread_writes_after_a_change_of_the_graph(mesh, server, monkeypatch):  # noqa: F811
    monkeypatch.setenv("NEURALMESH_NEO4J_URL", URL)
    view = neo4j_view.start(mesh.graph)
    try:
        mesh.send(the_course())
        for _ in range(100):
            if server.execute_query("MATCH (c:Course) RETURN count(c)").records[0][0] == 1 and _same(view, server, mesh.graph):
                break
            time.sleep(0.1)
        assert _same(view, server, mesh.graph) and server.execute_query("MATCH (s:Session) RETURN count(s)").records[0][0] == 2
    finally:
        view.stop()
