# Security model and reporting

MyCodex is a local coding-agent project. Model-generated tool arguments and repository contents are untrusted input. Review requested operations before approving them.

## Current protections

- The web server binds to `127.0.0.1` and rejects non-local Host and Origin values.
- The web UI sends a Content Security Policy that permits scripts only from its own static origin, blocks plugins and external connections, and prevents framing. `X-Content-Type-Options`, `Referrer-Policy`, and `Permissions-Policy` headers further constrain browser behavior.
- Provider credentials are read from environment variables. Trajectories record the variable name, not its value; provider API errors redact the configured key before persistence.
- Provider base URLs reject URL user information, fragments, and credential-like query parameters so API keys are not accidentally written into run trajectories. Put credentials in the provider's environment variable.
- Provider requests use `MYCODEX_API_TIMEOUT_SECONDS` (default `120`, range `1`–`3600`). Automatic SDK retries are disabled for OpenAI, Anthropic, and Gemini so one Agent API call maps to one provider request; the Agent records the resulting timeout or API error and can resume from its saved trajectory.
- The Agent core does not print tool observations to process stdout/stderr. The Web UI delivers them through its bounded event stream and private run trajectory; the interactive CLI explicitly renders tool results to stderr.
- Host Git and Docker commands are resolved to absolute executable paths from PATH. Relative PATH entries and the server's current directory are excluded; Agent command execution and workspace diff inspection also exclude the selected workspace, so a repository-provided `git.exe` or `docker.exe` cannot be selected for those operations.
- Run trajectories contain task text, model responses, tool arguments, and tool results. On POSIX, atomic trajectory files are created with owner-only `0600` permissions. On Windows, file access follows the ACL inherited from the parent directory; trajectories are not encrypted.
- File inspection, search, and edits run directly in the local Agent/Web process; they are not inside the Docker container. They stay inside the selected workspace, reject common credential-like files (including `.netrc`, Vault tokens, and service-account keys) and the `secrets/`, `credentials/`, `.ssh/`, `.aws/`, `.azure/`, `.docker/`, `.pulumi/`, `.vault/`, `.gnupg/`, and `.kube/` directory trees, and enforce size limits. These are application-level checks, not OS isolation. Resolved paths are checked so symlinks cannot bypass those filters, and file inspection/editing rejects files with multiple hard links to avoid exposing aliases of files outside the workspace. `write_file` creates new files only and refuses overwrites; it uses an atomic same-directory link. Text replacement requires one unique match and writes atomically.
- `run_command` accepts at most 64 KiB of UTF-8 command text and uses Docker with a read-only container root, a bounded temporary filesystem, 256 KiB of returned output, resource limits, dropped Linux capabilities, `no-new-privileges`, and only the selected workspace mounted. Network access defaults to disabled.
- The workspace source is encoded as one quoted CSV field in Docker's `--mount` value. Commas and quotes in a valid workspace path cannot add or replace mount options; a live regression test covers a path that previously exposed host `/etc`.
- Workspace change review runs Git with repository fsmonitor and untracked-cache commands disabled, ignores system/global Git configuration, and disables external diff and text-conversion drivers so viewing a diff does not execute repository-configured programs on the host. Git output is streamed with 1 MB status and 1.5 MB diff caps; oversized output terminates the Git process, and each Git operation has a timeout. Untracked-file previews read at most 50 KB per file.

## Limits

Docker is a security boundary with its own daemon and host integration; this project does not provide a VM-level isolation guarantee. The user may explicitly enable container networking. Approved commands can read and modify any file within the mounted workspace, including files hidden from the direct file tools; file-secret filtering is a best-effort guard rather than a complete data-loss-prevention system.

The CLI defaults to approval before each command or file edit. `--approval-mode auto` skips those prompts and should be used only for trusted workspaces. The web workbench always requests approval for these mutations. Cancelling a run stops Agent-side processing immediately; an already-sent provider request may continue until its configured request timeout and may still incur provider charges. When the Web service shuts down, active runs receive cancellation, pending approval waits are released, and worker threads are joined for up to 15 seconds so sandbox cleanup and a `cancelled` trajectory checkpoint can finish before exit. A worker that exceeds this shutdown deadline may not save its final checkpoint; the service logs only the affected run IDs for diagnosis.

The live isolation tests require Docker and a pre-pulled image. Until they pass on a supported host, do not treat the sandbox as validated for hostile repositories. Avoid running MyCodex on workspaces you do not trust.

## Reporting a vulnerability

For a public GitHub repository, report suspected vulnerabilities through GitHub's private security advisory feature when it is enabled. Include the affected version, reproduction steps, and impact. Do not include API keys or private repository data in a public issue.
