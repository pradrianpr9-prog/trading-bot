name: register-commands
on:
  workflow_dispatch:   # run this once by hand from the Actions tab
jobs:
  register:
    runs-on: ubuntu-latest
    steps:
      - name: Register the slash commands with Discord
        env:
          APP_ID: ${{ secrets.DISCORD_APP_ID }}
          TOKEN: ${{ secrets.DISCORD_BOT_TOKEN }}
        run: |
          cat > cmds.json <<'JSON'
          [
            {"name": "stats", "description": "Show the bot's stats", "type": 1},
            {"name": "score", "description": "Show the bot's Involio-style score", "type": 1},
            {"name": "portfolio", "description": "Show a visual of the bot's portfolio", "type": 1},
            {"name": "open", "description": "Show all trades the bot has open right now", "type": 1}
          ]
          JSON
          curl --fail-with-body -sS -X PUT "https://discord.com/api/v10/applications/$APP_ID/commands" \
            -H "Authorization: Bot $TOKEN" \
            -H "Content-Type: application/json" \
            -d @cmds.json
          echo
          echo "Commands registered."
