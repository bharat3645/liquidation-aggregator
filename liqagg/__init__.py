"""Liquidation & Tender Aggregator — single-machine edition.

A self-contained collapse of the distributed reference architecture
(Temporal + Kafka + K8s + MinIO + Postgres/pgvector + Redis) into one
process that runs on a single computer.

Design posture:
  * Zero heavy dependencies in the core (stdlib + numpy + pyyaml + requests).
  * Every "engine" (OCR, LLM, embeddings, fetch) is an interface with a
    preferred backend (PaddleOCR, Ollama, BGE-m3, Playwright) AND an
    always-works fallback, so the system runs the moment it is installed
    and sharpens as you add the heavy backends.
"""

__version__ = "0.1.0"
