#!/bin/bash
# PreToolUse hook for Bash and Monitor: refuse commands that would print secrets.
# Exit 2 blocks the command and shows the message below to the assistant.
# It is a guard against accidents, not a security boundary: a determined command can get around it.

command=$(jq -r '.tool_input.command // empty' 2>/dev/null)

block() {
  echo "Blocked: this command could print a secret ($1). Ask the user to run it themselves with '! <command>' if it is needed." >&2
  exit 2
}

# A .env file (but .env.example and .env.sample are fine), however it is read.
if printf '%s' "$command" | grep -Eq '(^|[^[:alnum:]_.-])\.env(\.(local|production|development|prod|dev|test))?([^[:alnum:]_.-]|$)'; then
  block "it mentions a .env file"
fi

# Printing the whole environment.
if printf '%s' "$command" | grep -Eq '(^|[;&|(]|&&|\|\|)[[:space:]]*(env|printenv|export[[:space:]]+-p|declare[[:space:]]+-[xp]+|set)[[:space:]]*($|[;&|)])'; then
  block "it prints every environment variable"
fi

# Printing a variable whose name looks like a secret.
if printf '%s' "$command" | grep -Eiq '\$\{?[A-Za-z0-9_]*(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)[A-Za-z0-9_]*'; then
  block "it expands a variable named like a secret"
fi

exit 0
