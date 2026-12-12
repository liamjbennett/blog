#!/bin/bash

# Directory for weeknotes
WEEKNOTE_DIR="content/weeknotes"

# Get current year
CURRENT_YEAR=$(date +%Y)

# Get today's date
TODAY=$(date +%Y-%m-%d)

# Find the highest weeknote number so far
LAST_NUM=$(ls -1 "${WEEKNOTE_DIR}/${CURRENT_YEAR}"/*-weeknote-*.md 2>/dev/null \
  | grep -oE 'weeknote-[0-9]+' \
  | grep -oE '[0-9]+' \
  | sort -n \
  | tail -n 1)

if [ -z "$LAST_NUM" ]; then
  NEXT_NUM=1
else
  NEXT_NUM=$((LAST_NUM + 1))
fi

# Always calculate the previous week's Monday and Friday
MONDAY=$(date -v-Mon +%d-%b-%Y)
FRIDAY=$(date -v-Fri +%d-%b-%Y)

# Filename format: YYYY-MM-DD-weeknote-NN.md
FILENAME="${WEEKNOTE_DIR}/${CURRENT_YEAR}/${TODAY}-weeknote-${NEXT_NUM}.md"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="${SCRIPT_DIR}/../blog/bin/python"
[ -x "$PYTHON" ] || PYTHON="python3"

echo "🎧 Fetching podcast listening minutes..."
if ! PODCAST_MINUTES=$("$PYTHON" "${SCRIPT_DIR}/podcast_listening.py" --minutes-only); then
  echo "⚠️  Could not fetch podcast listening minutes; using placeholder." >&2
  PODCAST_MINUTES=""
fi
if ! [[ "$PODCAST_MINUTES" =~ ^[0-9]+$ ]]; then
  PODCAST_MINUTES="XX"
fi

echo "👟 Fetching average weekly steps..."
if ! AVG_STEPS=$("$PYTHON" "${SCRIPT_DIR}/step_tracking.py"); then
  echo "⚠️  Could not fetch average weekly steps; using placeholder." >&2
  AVG_STEPS=""
fi
if ! [[ "$AVG_STEPS" =~ ^[0-9][0-9,]*$ ]]; then
  AVG_STEPS="XX"
fi

echo "📚 Fetching book pages read..."
if ! BOOK_PAGES=$("$PYTHON" "${SCRIPT_DIR}/reading_progress.py"); then
  echo "⚠️  Could not fetch book pages read; using placeholder." >&2
  BOOK_PAGES=""
fi
if ! [[ "$BOOK_PAGES" =~ ^\*\ [0-9]+\ book\ pages\ read ]]; then
  BOOK_PAGES="* XX book pages read"
fi

# Fall back to placeholders so a Todoist/IMDb failure doesn't block the weeknote
echo "📺 Fetching TV watching history..."
if ! TV_HISTORY=$("$PYTHON" "${SCRIPT_DIR}/tv_watching_history.py"); then
  echo "⚠️  Could not fetch TV watching history; using placeholders." >&2
  TV_HISTORY=""
fi
if [ -z "$TV_HISTORY" ]; then
  TV_HISTORY=$'*\n*'
fi

# Create the markdown file with frontmatter
cat > "$FILENAME" <<EOF
---
author: "liamjbennett"
title: "${CURRENT_YEAR} - Week Note ${NEXT_NUM}"
date: "${TODAY}"
description: "${MONDAY} - ${FRIDAY}"
series: ["weeknotes"]
ShowToc: false
ShowBreadCrumbs: false
thumbnail: "/img/main/profile.jpg"
draft: true
---

XXX
<br></br>

* -
<br></br>
 
* -
<br></br>

* -
<br></br>

* -
<br></br>

📈 - This weeks stats:
* ${PODCAST_MINUTES} minutes of podcasts
* ${AVG_STEPS} average weekly steps
${BOOK_PAGES}
<br></br>

<!-- vale off -->
📺 - This weeks background entertainment:
${TV_HISTORY}
<!-- vale on -->
EOF

echo "✅ Created new weeknote: $FILENAME"

