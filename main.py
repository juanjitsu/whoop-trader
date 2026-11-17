name: Whoop Trader

on:
  schedule:
    # A cada 30 min, das 5h30 às ~20h30 (horário da Califórnia). Cron do GitHub é em UTC.
    # 12:30 UTC = 5h30 no horário de verão; 13:30 UTC = 5h30 no inverno.
    - cron: "30 12 * * *"
    - cron: "*/30 13-23,0-4 * * *"
  workflow_dispatch: {}

permissions:
  contents: write

concurrency:
  group: whoop-trader
  cancel-in-progress: false

jobs:
  run:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@v4

      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
          cache: pip

      - run: pip install -r requirements.txt

      - name: Rodar
        env:
          WHOOP_CLIENT_ID: ${{ secrets.WHOOP_CLIENT_ID }}
          WHOOP_CLIENT_SECRET: ${{ secrets.WHOOP_CLIENT_SECRET }}
          TELEGRAM_TOKEN: ${{ secrets.TELEGRAM_TOKEN }}
          STATE_KEY: ${{ secrets.STATE_KEY }}
          WHOOP_REDIRECT_URI: ${{ vars.WHOOP_REDIRECT_URI || 'http://localhost:8080/callback' }}
        run: python main.py run

      - name: Salvar dados
        if: always()
        run: |
          git config user.name "whoop-bot"
          git config user.email "whoop-bot@users.noreply.github.com"
          git add state.enc data/ 2>/dev/null || true
          git diff --cached --quiet || (git commit -m "Atualiza dados" && git pull --rebase && git push)
