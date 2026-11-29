import os

import numpy as np

from vacfinder.dense import DenseIndex

def words(n, word="w"):
	return " ".join([word] * n)

def test_never_over_limit():
	texts = [words(40), words(70), words(5), words(130), words(30)]
	for chunk in DenseIndex.make_chunks(texts, 50):
		assert len(chunk.split()) <= 50

def test_long_review_is_split():
	chunks = DenseIndex.make_chunks([words(120)], 50)
	assert [len(c.split()) for c in chunks] == [50, 50, 20]

def test_short_reviews_stay_together():
	chunks = DenseIndex.make_chunks([words(10, "a"), words(10, "b")], 50)
	assert chunks == [words(10, "a") + " " + words(10, "b")]

def test_whole_review_moves_to_next_chunk():
	# 30 + 30 does not fit in 50, so the second review starts a new chunk
	chunks = DenseIndex.make_chunks([words(30, "a"), words(30, "b")], 50)
	assert chunks == [words(30, "a"), words(30, "b")]

def test_leftover_is_last_chunk():
	chunks = DenseIndex.make_chunks([words(30, "a"), words(30, "b"), words(10, "c")], 50)
	assert chunks[-1] == words(30, "b") + " " + words(10, "c")

def test_long_review_flushes_current():
	chunks = DenseIndex.make_chunks([words(10, "a"), words(60, "b")], 50)
	assert chunks[0] == words(10, "a")
	assert len(chunks) == 3

def test_exact_limit():
	assert len(DenseIndex.make_chunks([words(50)], 50)) == 1

def test_cleans_text():
	chunks = DenseIndex.make_chunks(["(Translated by Google) nice\n\nbeach (Original) 海"], 50)
	assert chunks == ["nice beach"]

def test_no_texts():
	assert DenseIndex.make_chunks([], 50) == []

# Cache handling, with a fake model so torch is not needed

class FakeModel:
	def __init__(self):
		self.calls = 0

	def encode(self, texts, **kwargs):
		self.calls += 1
		rows = np.zeros((len(texts), 4), dtype=np.float32)
		rows[:, 0] = 1.0
		return rows

PLACES = {"a": {"texts": ["great snorkeling here"], "ratings": [5]}}

def test_cache_is_reused(tmp_path):
	path = str(tmp_path / "c.npz")
	DenseIndex(PLACES, cache_path=path, model=FakeModel())
	model = FakeModel()
	DenseIndex(PLACES, cache_path=path, model=model)
	assert model.calls == 0

def test_unwritable_cache_still_builds(tmp_path):
	# The cache "folder" is a file, so saving fails, like a read-only mount
	blocker = tmp_path / "not_a_dir"
	blocker.write_text("x")
	index = DenseIndex(PLACES, cache_path=str(blocker / "c.npz"), model=FakeModel())
	assert [g for g, s in index.search("snorkeling")] == ["a"]

def test_corrupt_cache_is_rebuilt(tmp_path):
	path = tmp_path / "c.npz"
	path.write_bytes(b"not a zip file")
	model = FakeModel()
	index = DenseIndex(PLACES, cache_path=str(path), model=model)
	assert model.calls == 1
	assert index.matrix.shape == (1, 4)
	# The rebuilt cache was written and is good now
	again = FakeModel()
	DenseIndex(PLACES, cache_path=str(path), model=again)
	assert again.calls == 0

def test_save_leaves_no_temp_files(tmp_path):
	DenseIndex(PLACES, cache_path=str(tmp_path / "c.npz"), model=FakeModel())
	assert sorted(os.listdir(tmp_path)) == ["c.npz"]

def test_failed_write_keeps_old_cache(tmp_path, monkeypatch):
	# A write that dies halfway (disk full, crash) must not damage the cache that is already there
	path = str(tmp_path / "c.npz")
	DenseIndex(PLACES, cache_path=path, model=FakeModel())

	def half_write(f, **kwargs):
		if isinstance(f, str):
			f = open(f, "wb")
		f.write(b"partial")
		f.flush()
		raise OSError("disk full")
	monkeypatch.setattr("vacfinder.dense.np.savez", half_write)

	# Different data, so it re-encodes and tries to save over the old file
	DenseIndex({"b": {"texts": ["other place entirely"]}}, cache_path=path, model=FakeModel())
	monkeypatch.undo()

	model = FakeModel()
	DenseIndex(PLACES, cache_path=path, model=model)
	assert model.calls == 0
	assert sorted(os.listdir(tmp_path)) == ["c.npz"]

class TopicModel:
	# Fake model: each text points along the topic of its words, so "reef" lands near "snorkeling"
	TOPICS = {"snorkeling": 0, "reef": 0, "fish": 0, "burgers": 1, "fries": 1, "food": 1}

	def __init__(self):
		self.calls = 0

	def encode(self, texts, **kwargs):
		self.calls += 1
		rows = np.full((len(texts), 3), 0.01, dtype=np.float32)
		for i, text in enumerate(texts):
			for w in text.lower().split():
				if w in self.TOPICS:
					rows[i, self.TOPICS[w]] += 1.0
		return rows / np.linalg.norm(rows, axis=1, keepdims=True)

# chunk_words=3 keeps the two reviews in separate chunks
TWO_TOPICS = {"m": {"texts": ["great snorkeling here", "tasty burgers fries"], "ratings": [5, 5]}}

def test_best_chunk_follows_query():
	index = DenseIndex(TWO_TOPICS, chunk_words=3, model=TopicModel())
	assert index.best_chunk_text("m", "reef") == "great snorkeling here"
	assert index.best_chunk_text("m", "food") == "tasty burgers fries"

def test_best_chunk_ignores_other_searches():
	# Another request searching in between must not change this query's snippet
	index = DenseIndex(TWO_TOPICS, chunk_words=3, model=TopicModel())
	index.search("reef")
	index.search("food")
	assert index.best_chunk_text("m", "reef") == "great snorkeling here"

def test_best_chunk_unknown_place():
	index = DenseIndex(TWO_TOPICS, chunk_words=3, model=TopicModel())
	assert index.best_chunk_text("nope", "reef") is None

def test_query_vector_is_cached():
	model = TopicModel()
	index = DenseIndex(TWO_TOPICS, chunk_words=3, model=model)
	after_build = model.calls
	index.search("reef")
	index.best_chunk_text("m", "reef")
	index.best_chunk_text("m", "reef")
	assert model.calls == after_build + 1

def test_cache_without_fingerprint_is_rebuilt(tmp_path):
	path = str(tmp_path / "c.npz")
	np.savez(path, matrix=np.zeros((1, 4)))
	model = FakeModel()
	DenseIndex(PLACES, cache_path=path, model=model)
	assert model.calls == 1
