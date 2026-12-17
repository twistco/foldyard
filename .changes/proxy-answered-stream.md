---
section: Fixed
bump: patch
---

- **An upload the egress proxy refuses no longer crashes it once per chunk.** mitmproxy decides to
  stream a request body larger than 1 MiB before the proxy has judged the request, and it can't
  stream a request the proxy then answers itself (a refused host, a held or failed credential). It
  raised, and then raised again for every chunk of the body that followed, each time writing a
  traceback with the chunk's bytes into the supervisor log: one refused upload wrote 10 GB in an
  hour. The proxy now resets such a request instead, and its row in the egress log still says why.
  Over HTTP/2 the client sees the stream reset. Over HTTP/1.1, mitmproxy leaves the connection open,
  so the client waits for its own timeout, as it did before.
