"""Uploads into the shared documents folder (ADR 0020, issue #251).

An administrator adds a file from the chat input; the API gateway streams it over loopback to
this agent, which writes it into ``uploads.subfolder`` of its first enabled source root, records
what it wrote, and queues a normal pipeline run. From there the file takes the normal path:
parsing, classification, and the shared index. Nothing about it is private.

Modules:
    names    the file name the agent writes: sanitized, server-generated, never the client's path
    store    the target folder (root containment, no links), the exclusive write, the records
    api      the /uploads routes, behind the projects bearer token (polder_sdk.bearer)

Logs carry upload ids, sizes and sha256 digests; a file name appears at DEBUG level at most.
"""
