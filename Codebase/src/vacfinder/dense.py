"""Dense (embedding) index over place reviews."""
import functools
import hashlib
import os
import tempfile
import zipfile

import numpy as np

from vacfinder.textproc import clean

class DenseIndex:
	def __init__(self, places, chunk_words=150, model_name="all-MiniLM-L6-v2", cache_path=None, model=None):
		# places: {gmap_id: {"texts": [...], "ratings": [...]}} from load_places
		# cache_path: optional .npz file to save/load the encoded chunks
		# model: an already loaded SentenceTransformer, so several indexes can share one
		if model is None:
			# Imported here so the chunking code can be used without loading torch
			from sentence_transformers import SentenceTransformer
			model = SentenceTransformer(model_name)
		self.model = model
		# Query vectors are cached, so building snippets doesn't re-encode the query for every result
		self.encode_query = functools.lru_cache(maxsize=128)(self._encode_query)

		# Split every place's reviews into chunks, remembering the owner of each chunk
		# Chunk strings are not kept afterwards (saves memory)
		self.chunk_words = chunk_words
		self.texts = {}
		chunks = []
		self.chunk_place = []
		for gmap_id, info in places.items():
			self.texts[gmap_id] = info["texts"]
			for chunk in self.make_chunks(info["texts"], chunk_words):
				chunks.append(chunk)
				self.chunk_place.append(gmap_id)

		# Which rows of the chunk matrix belong to each place
		self.place_rows = {}
		for i, gmap_id in enumerate(self.chunk_place):
			if gmap_id not in self.place_rows:
				self.place_rows[gmap_id] = []
			self.place_rows[gmap_id].append(i)

		# Fingerprint of everything that affects the vectors. If the data, chunk size,
		# or model changes, the fingerprint changes and the cache gets rebuilt
		hasher = hashlib.sha256(f"{model_name}|{chunk_words}".encode("utf-8"))
		for gmap_id, chunk in zip(self.chunk_place, chunks):
			hasher.update(f"\n{gmap_id}\t{chunk}".encode("utf-8"))
		fingerprint = hasher.hexdigest()

		# Use the cached vectors if they were built from exactly these chunks
		if cache_path is not None and os.path.exists(cache_path):
			# A corrupt or old-format file is treated like a stale one: rebuild instead of crashing
			try:
				with np.load(cache_path) as cached:
					if str(cached["fingerprint"]) == fingerprint:
						# We store in float16 to save memory
						self.matrix = cached["matrix"].astype(np.float16)
						return
				print("Embedding cache is out of date, rebuilding...")
			except (OSError, ValueError, KeyError, EOFError, zipfile.BadZipFile) as e:
				print("Embedding cache could not be read (" + str(e) + "), rebuilding...")

		# One row per chunk, 384 numbers each. Normalized, so dot product = cosine similarity
		# This is the slow part: the model runs over every chunk
		matrix = self.model.encode(chunks, normalize_embeddings=True, show_progress_bar=True)

		# Saving is best effort: on a read-only cache (like the Docker mount) keep the vectors in memory
		if cache_path is not None:
			self.save_cache(cache_path, matrix, fingerprint)
		self.matrix = np.asarray(matrix).astype(np.float16)

	@staticmethod
	def save_cache(cache_path, matrix, fingerprint):
		# Written to a temp file and renamed into place, so a crash or another process writing at the
		# same time can never leave a half-written cache behind. The rename replaces the file in one step
		tmp_path = None
		try:
			cache_dir = os.path.dirname(os.path.abspath(cache_path))
			os.makedirs(cache_dir, exist_ok=True)
			fd, tmp_path = tempfile.mkstemp(dir=cache_dir, suffix=".tmp")
			# A file object, not a path, because np.savez adds ".npz" to paths that don't end in it
			with os.fdopen(fd, "wb") as f:
				np.savez(f, matrix=matrix, fingerprint=np.array(fingerprint))
			os.replace(tmp_path, cache_path)
		except OSError as e:
			print("Could not save embedding cache (" + str(e) + "), using the vectors in memory only")
			if tmp_path is not None and os.path.exists(tmp_path):
				os.remove(tmp_path)

	def _encode_query(self, query):
		q = self.model.encode([query], normalize_embeddings=True)[0]
		# Shared between threads through the cache, so make sure nobody changes it
		q.flags.writeable = False
		return q

	# Returns the text of the place's chunk closest to the query (or None if the place has no chunks)
	# Takes the query instead of remembering the last search, so parallel requests can't mix up snippets
	def best_chunk_text(self, gmap_id, query):
		rows = self.place_rows.get(gmap_id)
		if not rows:
			return None
		sims = self.matrix[rows].astype(np.float32) @ self.encode_query(query)
		return self.make_chunks(self.texts[gmap_id], self.chunk_words)[int(np.argmax(sims))]

	@staticmethod
	def make_chunks(texts, chunk_words):
		# Pack whole reviews into chunks of at most chunk_words words.
		chunks = []
		cur_words = []
		for text in texts:
			words = clean(text).split()

			# A single review longer than the limit gets split into pieces on its own
			if len(words) > chunk_words:
				if len(cur_words) > 0:
					chunks.append(" ".join(cur_words))
					cur_words = []
				for start in range(0, len(words), chunk_words):
					chunks.append(" ".join(words[start:start + chunk_words]))
				continue

			# Close the current chunk if this review would push it over the limit
			if len(cur_words) + len(words) > chunk_words:
				chunks.append(" ".join(cur_words))
				cur_words = []
			cur_words += words

		# Leftover words become the last chunk
		if len(cur_words) > 0:
			chunks.append(" ".join(cur_words))
		return chunks

	def search(self, query, k=10, candidates=None):
		# Returns [(gmap_id, score), ...] sorted best-first
		# candidates: optional list of gmap_ids, only these places get scored
		q = self.encode_query(query)

		if candidates is None:
			candidates = list(self.place_rows.keys())

		# Similarity of the query to the chunks of each candidate place
		place_sims = {}
		for gmap_id in candidates:
			if gmap_id not in self.place_rows:
				continue
			rows = self.place_rows[gmap_id]
			sims = self.matrix[rows].astype(np.float32) @ q
			place_sims[gmap_id] = [float(s) for s in sims]

		# Place score: best chunk, mixed with the average of its top 3 chunks
		scores = {}
		for gmap_id, sim_list in place_sims.items():
			sim_list.sort(reverse=True)
			best = sim_list[0]
			top3_avg = sum(sim_list[:3]) / len(sim_list[:3])
			scores[gmap_id] = 0.6 * best + 0.4 * top3_avg

		ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
		return ranked[:k]
