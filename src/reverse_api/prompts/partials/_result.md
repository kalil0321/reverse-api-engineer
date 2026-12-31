

**What it prints:** run the way `{run_command}` runs it, the client prints its result on stdout as JSON and nothing else (a JSON list when the result is a list), and what is meant for a person (progress, totals, warnings) on stderr. `reverse-api-engineer check` reads that JSON to tell whether the site has changed. When the user asks for another format or a file, do what they ask instead.