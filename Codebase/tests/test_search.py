import threading
import time

from vacfinder.geo import find_loc, radius_search
from vacfinder.dense import DenseIndex
from vacfinder.search import Searcher

def make_place(gmap_id, name, texts, rating=4.0):
	return {
		"id": gmap_id, "name": name, "categories": ["Place"], "texts": texts,
		"avg_rating": rating, "n_reviews": len(texts), "group": "LODGING", "lat": 0.0, "lon": 0.0,
	}

PLACES = [
	make_place("a", "Palm Resort", ["Great snorkeling right off the beach", "Beach was clean and snorkeling gear was free"]),
	make_place("b", "City Hotel", ["Parking was a nightmare downtown", "Room was loud at night"], rating=3.0),
	make_place("c", "Quiet Inn", ["Lovely garden and friendly staff"], rating=4.8),
]

def make_searcher():
	# No model needed, BM25 never touches the dense index
	searcher = Searcher("unused", "unused", None)
	for p in PLACES:
		searcher.place_map[p["id"]] = p
		searcher.place_region[p["id"]] = "Test"
	return searcher

def test_bm25_only_ranks_candidates():
	searcher = make_searcher()
	results = searcher.search("snorkeling beach", [PLACES[1], PLACES[2]], ranker="BM25")
	ids = [p["id"] for p, s in results]
	assert "a" not in ids

def test_bm25_best_first():
	searcher = make_searcher()
	results = searcher.search("snorkeling beach", PLACES, ranker="BM25")
	assert results[0][0]["id"] == "a"

def test_name_only_query_uses_rating():
	searcher = make_searcher()
	results = searcher.search("", PLACES, ranker="BM25")
	assert results[0][0]["id"] == "c"

def test_empty_candidates():
	assert make_searcher().search("beach", [], ranker="BM25") == []

def test_snippet_picks_matching_review():
	searcher = make_searcher()
	snippet = searcher.best_snippet(PLACES[1], "parking")
	assert "Parking" in snippet

def test_only_stopwords_uses_rating():
	searcher = make_searcher()
	results = searcher.search("the in of", PLACES, ranker="BM25")
	assert results[0][0]["id"] == "c"

def test_rating_ties_use_review_count():
	a = make_place("a", "A", ["one review here"], rating=4.0)
	b = make_place("b", "B", ["one", "two"], rating=4.0)
	results = make_searcher().search("", [a, b], ranker="BM25")
	assert [p["id"] for p, s in results] == ["b", "a"]

def test_null_avg_rating():
	# Places with no rating go last and get score 0
	nope = make_place("n", "No Rating", ["nothing yet"], rating=None)
	results = make_searcher().search("", [nope, PLACES[1]], ranker="BM25")
	assert [p["id"] for p, s in results] == ["b", "n"]
	assert results[1][1] == 0

def test_null_n_reviews():
	nope = make_place("n", "No Count", ["nothing yet"], rating=4.0)
	nope["n_reviews"] = None
	results = make_searcher().search("", [nope, PLACES[2]], ranker="BM25")
	assert results[0][0]["id"] == "c"

def test_k_limit_on_rating_path():
	results = make_searcher().search("", PLACES, ranker="BM25", k=2)
	assert len(results) == 2

def test_query_no_match():
	results = make_searcher().search("zzzz", PLACES, ranker="BM25")
	assert results == []

def test_place_without_reviews():
	# Name and categories still count as text
	empty = make_place("e", "Snorkel Shack", [])
	searcher = make_searcher()
	searcher.place_map["e"] = empty
	results = searcher.search("snorkel", [empty, PLACES[1]], ranker="BM25")
	assert [p["id"] for p, s in results] == ["e"]

def test_snippet_no_texts():
	empty = make_place("e", "Empty", [])
	searcher = make_searcher()
	searcher.place_region["e"] = "Test"
	assert searcher.best_snippet(empty, "beach") == ""

def test_snippet_cut_at_300():
	place = make_place("l", "Long", ["word " * 200])
	searcher = make_searcher()
	searcher.place_region["l"] = "Test"
	snippet = searcher.best_snippet(place, "word")
	assert len(snippet) <= 303
	assert snippet.endswith("...")

def test_snippet_cleans_translation():
	place = make_place("t", "T", ["(Translated by Google) Nice beach\n\n(Original)\n良い"])
	searcher = make_searcher()
	searcher.place_region["t"] = "Test"
	assert searcher.best_snippet(place, "beach") == "Nice beach"

def test_place_name_only_query():
	# find_loc strips the name, so the rest is empty and ratings decide
	entries = [{"name": "Waikiki", "key": "waikiki", "kind": "area", "n_places": 0}]
	entry, rest = find_loc("Waikiki", entries)
	assert rest == ""
	results = make_searcher().search(rest, PLACES, ranker="BM25")
	assert results[0][0]["id"] == "c"

def test_no_places_in_radius():
	# The radius filter finds nothing, so the search gets no candidates
	found = radius_search(PLACES, 50.0, 50.0, 10)
	assert found == []
	assert make_searcher().search("beach", [p for d, p in found], ranker="BM25") == []

TRANSLATED_FIRST = ["(Translated by Google) Nice boat\n\n(Original)\nBonito barco", "Amazing snorkeling with turtles"]

def test_reviews_after_translated_one_are_indexed():
	# A translated review must not cut off the reviews that come after it
	place = make_place("t", "Boat Tours", TRANSLATED_FIRST)
	tokens = make_searcher().get_tokens(place)
	assert "snorkeling" in tokens
	assert "boat" in tokens
	assert "bonito" not in tokens

def test_bm25_finds_place_with_translated_review():
	place = make_place("t", "Boat Tours", TRANSLATED_FIRST)
	results = make_searcher().search("snorkeling", [place, PLACES[1]], ranker="BM25")
	assert [p["id"] for p, s in results] == ["t"]

def test_demo_build_docs_keeps_reviews_after_translated_one():
	from vacfinder.demo import build_docs
	tokens = build_docs({"t": {"texts": TRANSLATED_FIRST, "ratings": [5, 5]}})["t"]
	assert "snorkeling" in tokens
	assert "bonito" not in tokens

def test_snippet_uses_closest_chunk_for_its_own_query():
	# No review has the word "reef", so the snippet comes from the dense index,
	# and a later search for something else must not change it
	from test_dense_chunks import TopicModel
	place = make_place("m", "Mixed", ["great snorkeling here", "tasty burgers fries"])
	searcher = make_searcher()
	searcher.place_region["m"] = "Test"
	searcher.dense_indexes["Test"] = DenseIndex({"m": {"texts": place["texts"]}}, chunk_words=3, model=TopicModel())
	searcher.dense_indexes["Test"].search("food")
	assert searcher.best_snippet(place, "reef") == "great snorkeling here"
	assert searcher.best_snippet(place, "food") == "tasty burgers fries"

def fake_region_loader(region_dir, region):
	return [make_place(region + str(i), "P", ["x"]) for i in range(3)]

def test_dense_built_once_for_parallel_requests(monkeypatch):
	# Several first requests for the same region at once: one builds, the rest reuse it
	builds = []
	def slow_index(docs, **kwargs):
		builds.append(1)
		time.sleep(0.2)
		return object()
	monkeypatch.setattr("vacfinder.search.load_region", fake_region_loader)
	monkeypatch.setattr("vacfinder.search.DenseIndex", slow_index)
	searcher = Searcher("unused", "unused", None)

	got = []
	threads = [threading.Thread(target=lambda: got.append(searcher.get_dense("Hawaii"))) for _ in range(5)]
	for t in threads: t.start()
	for t in threads: t.join()
	assert len(builds) == 1
	assert len(got) == 5 and all(g is got[0] for g in got)

def test_building_one_region_does_not_block_another(monkeypatch):
	# Hawaii's build only finishes after Alaska's, so this would hang if builds blocked each other
	alaska_done = threading.Event()
	def index(docs, **kwargs):
		if next(iter(docs)).startswith("Hawaii"):
			assert alaska_done.wait(timeout=5), "Alaska was blocked behind Hawaii"
		return object()
	monkeypatch.setattr("vacfinder.search.load_region", fake_region_loader)
	monkeypatch.setattr("vacfinder.search.DenseIndex", index)
	searcher = Searcher("unused", "unused", None)

	errors = []
	def build_hawaii():
		try:
			searcher.get_dense("Hawaii")
		except AssertionError as e:
			errors.append(e)
	hawaii = threading.Thread(target=build_hawaii)
	hawaii.start()
	time.sleep(0.05)
	searcher.get_dense("Alaska")
	alaska_done.set()
	hawaii.join()
	assert errors == []

def test_get_places_threads_with_eviction(monkeypatch):
	# 3 regions through a 2-region cache from several threads, nothing should raise
	monkeypatch.setattr("vacfinder.search.load_region", lambda d, r: [make_place(r + str(i), "P", ["x"]) for i in range(5)])
	searcher = Searcher("unused", "unused", None)
	searcher.max_regions = 2
	errors = []
	def work():
		try:
			for i in range(300):
				region = "r" + str(i % 3)
				assert all(p["id"].startswith(region) for p in searcher.get_places(region))
		except Exception as e:
			errors.append(e)
	threads = [threading.Thread(target=work) for _ in range(4)]
	for t in threads: t.start()
	for t in threads: t.join()
	assert errors == []
