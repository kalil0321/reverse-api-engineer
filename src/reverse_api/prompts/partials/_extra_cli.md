
**Command-line tool:** also write a CLI beside the client, `{scripts_dir}/cli{extension}`, that a person or an agent can run from a shell:
- One subcommand per operation of the client, with typed options and a useful `--help`
- It imports the client instead of copying its code, and loads credentials the same way, from the `.env` beside it. Importing the client must run nothing: its example usage runs only when the client is run directly (`if __name__ == "__main__":` in Python, an entry-point check in JavaScript and TypeScript)
- Results go to stdout as JSON, errors to stderr with a non-zero exit code
- Parse arguments with the standard library (`argparse` in Python, `parseArgs` from `node:util` in JavaScript and TypeScript) rather than a new dependency
- Test it: run `--help`, then one real subcommand that only reads, and fix what fails. If every operation changes something, stop at `--help` and say so in the README
- Add a section to `{scripts_dir}/README.md` with its subcommands and an example
