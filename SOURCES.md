# Sources

I wrote the relay and its tests independently. I used the following references to choose interfaces and compare existing implementations. The source notes identify the repository revisions I consulted.

* The official Codex repository informed my use of the calling task ID and tool result as the return channel.
* The official Codex plugin for Claude Code, revision `db52e28f4d9ded852ab3942cea316258ae4ef346`, informed the distinction between a session, a review verdict and a delivery result. Its companion script, App Server integration and Stop hook belong to the upstream plugin. This relay uses the opposite direction and runs the CLI directly.
* Duet, revision `b4450fa`, provided an example of a recorded handoff. I used that idea. The relay has its own runtime and uses no upstream scheduler or permission configuration.
* I consulted the Claude Code documentation on programmatic use, structured output, session resumption, session naming and moving from the CLI to Desktop. The relay uses the print, session and desktop interfaces. I did not use Remote Control.

The repository contains no vendored implementation, media or upstream dataset. The offline fixtures use invented review data, a synthetic terminal display and the short command and status strings required to exercise the interface. The MIT license covers the files distributed here. Current service and GUI behavior require a live check.
