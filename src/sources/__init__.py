"""Data source adapters (design.md 4): nyfed, nic, edgar, fdic.

Package marker. Every module here fetches through ``http_client.Fetcher`` and
returns ``models.Candidate`` objects; no module opens its own network connection.
"""
