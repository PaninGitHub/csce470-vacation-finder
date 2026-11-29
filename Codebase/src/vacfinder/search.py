import os
import sys
import threading

from vacfinder.textproc import clean, tokenize
from vacfinder.bm25 import BM25
from vacfinder.dense import DenseIndex
from vacfinder.hybrid import fuse
from vacfinder.places import load_region

RANKERS = ["BM25", "Dense", "Hybrid"]

class Searcher:
	def __init__(self, final_dir, cache_dir, model):
		self.final_dir = final_dir
		self.cache_dir = cache_dir
		self.model = model

		# Only this many regions stay in memory, the least recently used one is dropped
		self.max_regions = int(os.environ.get("REGION_CACHE", "4"))

		# Filled in by get_places, one region at a time
		self.regions = {}
		self.place_map = {}
		self.place_region = {}
		self.tokens = {}
		self.dense_indexes = {}

		# Endpoints run in a threadpool, so loading and evicting regions must not overlap
		self.lock = threading.RLock()
		# One lock per region, held while its dense index is built (see get_dense)
		self.build_locks = {}

	def get_places(self, region):
		# Loads a region file the first time it is asked for
		with self.lock:
			if region not in self.regions:
				self.regions[region] = load_region(self.final_dir, region)
				for p in self.regions[region]:
					self.place_map[p["id"]] = p
					self.place_region[p["id"]] = region
			else:
				# Move to the back of the dict, which keeps it ordered by last use
				self.regions[region] = self.regions.pop(region)

			# Drop the least recently used regions, with everything built from them
			while len(self.regions) > self.max_regions:
				old = next(iter(self.regions))
				for p in self.regions.pop(old):
					self.place_map.pop(p["id"], None)
					self.place_region.pop(p["id"], None)
					self.tokens.pop(p["id"], None)
				self.dense_indexes.pop(old, None)
			return self.regions[region]

	def get_tokens(self, place):
		# Name, categories and reviews all count, tokenized once per place
		if place["id"] not in self.tokens:
			# Clean each review on its own: clean() drops everything after "(Original)",
			# so cleaning the joined text would lose every review after a translated one
			reviews = " ".join(clean(t) for t in place["texts"])
			text = place["name"] + " " + " ".join(place["categories"]) + " " + reviews
			# Interned, so every place shares one copy of each word
			self.tokens[place["id"]] = [sys.intern(w) for w in tokenize(text)]
		return self.tokens[place["id"]]

	def get_dense(self, region):
		# Built the first time a region is needed
		with self.lock:
			if region in self.dense_indexes:
				return self.dense_indexes[region]
			build_lock = self.build_locks.setdefault(region, threading.Lock())

		# Only one thread builds a region. Others asking for the same region wait here and then
		# reuse its index, instead of all spending minutes encoding it and writing the same cache file.
		# Building holds only this region's lock, so other regions and BM25 searches keep going.
		# Lock order is always build_lock then self.lock, so they can't deadlock
		with build_lock:
			with self.lock:
				if region in self.dense_indexes:
					return self.dense_indexes[region]
				places = self.get_places(region)

			docs = {}
			for p in places:
				docs[p["id"]] = {"texts": p["texts"], "ratings": []}
			cache_path = os.path.join(self.cache_dir, region + "_dense.npz")
			index = DenseIndex(docs, cache_path=cache_path, model=self.model)

			with self.lock:
				# Only keep if region isn't evicted
				if region in self.regions:
					self.dense_indexes[region] = index
			return index

	def search(self, query, candidates, ranker="Hybrid", k=20):
		# candidates: list of place dicts. Returns [(place, score)] best first
		if len(candidates) == 0:
			return []

		# With only a place name in the query there is nothing to match, so use the ratings
		query_tokens = tokenize(query)
		if len(query_tokens) == 0:
			ranked = sorted(candidates, key=lambda p: (p["avg_rating"] or 0, p["n_reviews"] or 0), reverse=True)
			return [(p, p["avg_rating"] or 0) for p in ranked[:k]]

		results = []
		if ranker == "BM25":
			results = self.bm25_results(query_tokens, candidates, k)
		elif ranker == "Dense":
			results = self.dense_results(query, candidates, k)
		else:
			bm25_list = self.bm25_results(query_tokens, candidates, 100)
			dense_list = self.dense_results(query, candidates, 100)
			results = fuse([bm25_list, dense_list])[:k]

		by_id = {p["id"]: p for p in candidates}
		return [(by_id[gmap_id], score) for gmap_id, score in results]

	def bm25_results(self, query_tokens, candidates, k):
		# IDF is computed over the candidates only
		docs = {}
		for p in candidates:
			docs[p["id"]] = self.get_tokens(p)
		return BM25(docs).search(query_tokens, k=k)

	def dense_results(self, query, candidates, k):
		# Each region has its own index, so score each one and merge the lists
		by_region = {}
		with self.lock:
			for p in candidates:
				region = self.place_region.get(p["id"])
				if region is None:
					continue
				if region not in by_region:
					by_region[region] = []
				by_region[region].append(p["id"])

		results = []
		for region, ids in by_region.items():
			results += self.get_dense(region).search(query, k=k, candidates=ids)
		results.sort(key=lambda x: x[1], reverse=True)
		return results[:k]

	def best_snippet(self, place, query):
		# Review with the most query words in it, or the closest chunk if none match
		query_tokens = set(tokenize(query))
		best_text = None
		best_count = 0
		for text in place["texts"]:
			count = len(query_tokens & set(tokenize(clean(text))))
			if count > best_count:
				best_count = count
				best_text = text

		if best_text is None:
			# Closest chunk to the query, if the region's dense index is loaded and the query has words
			dense = self.dense_indexes.get(self.place_region.get(place["id"]))
			if dense is not None and len(query_tokens) > 0:
				best_text = dense.best_chunk_text(place["id"], query)

		# Otherwise just the first review
		if best_text is None:
			if len(place["texts"]) == 0:
				return ""
			best_text = place["texts"][0]

		text = clean(best_text)
		if len(text) > 300:
			text = text[:300].rsplit(" ", 1)[0] + "..."
		return text
