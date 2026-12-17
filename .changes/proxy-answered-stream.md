---
section: Fixed
bump: patch
---

- **An upload the egress proxy refuses gets its refusal, instead of crashing the proxy once per
  chunk.** mitmproxy decides to stream a request body larger than 1 MiB before the proxy has judged
  the request (or part-way through, when the body's length isn't declared), and it can't stream a
  request the proxy answers itself: a refused host, or a held or failed credential. It raised, then
  raised again for every chunk of the body that followed, each time writing a traceback with the
  chunk's bytes into the supervisor log: one refused upload wrote 10 GB in an hour, and the client
  never got an answer. The proxy now patches that one mitmproxy method, so the client gets the
  proxy's answer over HTTP/1.1 and HTTP/2, and the rest of the body is dropped. On a mitmproxy
  release that has changed the method, the proxy says so at startup and resets such a request
  instead; its row in the egress log still says why.
