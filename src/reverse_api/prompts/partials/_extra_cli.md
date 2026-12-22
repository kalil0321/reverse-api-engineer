
**Command-line tool:** also write a CLI beside the client, `{scripts_dir}/cli{extension}` (or the language's usual layout for a second program), that a person or an agent can run from a shell:
- One subcommand per operation of the client, with typed options and a useful `--help`
- It imports the client instead of copying its code, and loads credentials the same way, from the `.env` beside it
- Results go to stdout as JSON, errors to stderr with a non-zero exit code
- Parse arguments with the language's standard library (`argparse` in Python, `node:util` `parseArgs` in JavaScript and TypeScript, `flag` in Go) rather than a new dependency
- Test it: run `--help`, then one real read-only subcommand, and fix what fails
- Add a section to `{scripts_dir}/README.md` with its subcommands and an example
