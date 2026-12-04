name: Trading 212 Auto-Stop & 50-SMA Watcher

on:
  schedule:
    # Session 1: Starts 13:25 UTC (13:25 UK winter / 14:25 UK BST) -> covers NYSE open in all DST modes
    - cron: '25 13 * * 1-5'
    # Session 2: Starts 17:20 UTC -> covers afternoon session through 16:05 ET close year-round
    - cron: '20 17 * * 1-5'
  workflow_dispatch: # Allows 1-click manual test run anytime

jobs:
  run-watcher:
    runs-on: ubuntu-latest
    timeout-minutes: 255 # Max 4h 15m per session (well within GitHub's 360-min limit)

    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python 3.11
        uses: actions/setup-python@v5
        with:
          python-version: '3.11'

      - name: Install dependencies
        run: pip install requests yfinance pandas tzdata

      - name: Run Trading 212 Watcher
        env:
          T212_API_KEY: ${{ secrets.T212_API_KEY }}
          T212_API_SECRET: ${{ secrets.T212_API_SECRET }}
          T212_ENV: ${{ secrets.T212_ENV }}
        run: python t212_watcher.py
