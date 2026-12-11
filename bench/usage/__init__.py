"""Token usage parsers for Claude transcripts and Codex rollouts (DESIGN §8).

Standard library only, with no imports from the rest of `bench`: the same modules run on the host
over collected files and, read-only mounted, inside the no-network monitor container that reads
usage live (DESIGN §7). Every input is agent-writable, so every reader is bounded.
"""
