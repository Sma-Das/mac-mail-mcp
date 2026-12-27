"""Split deployment: the Mac agent (the only side that can read Mail) pushes
parsed messages + live read/flagged state to a Postgres backend that serves
MCP over HTTP. Attachments and links are fetched from the Mac on demand.
"""

PROTOCOL_VERSION = 1
