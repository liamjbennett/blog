---
ShowShareButtons: false
ShowReadingTime: false
ShowPostNavLinks: false
ShowBreadCrumbs: false
ShowCodeCopyButtons: false
ShowToc: false
title: "Changelog"
author: "."
categories:
  - sitePages
---

## Future
* Support audio for posts with voice clone and qwen3-tts.

## December 2026
* Added an RSS feed for snippets.
* Moved devlogs into posts and removed the separate devlog feed.
* Added weeknotes and snippets to the homepage.
* Added Internet Archive references to published posts and weeknotes where matching captures are available. IMDb links use the closest capture; other links require a capture within one month. Run `python3 scripts/archive_links.py` to update them and report links needing attention; rerun it to resume after a rate limit.
* Added `python3 scripts/check_dead_links.py` to check links in posts and weeknotes, including drafts, while ignoring archive.org links.

## May 2026
* Creating snippets from Readwise bookmarks

## Mar 2026
* Added [vale](https://vale.sh/) for spelling and british english checks.
* Updated [/now](/now) to add cover art for tv shows and books.
* Updated [/now](/now) to add players for spotify and pocketcasts.

## Dec 2025
* Refactored [/weeknotes](/weeknotes) into folders

## May 2025
* Added [/speaker](/speaker) page.

## April 2025
* Updated snippets to support images (and instagram posts)

## March 2025
* Migrated twitter archive to snippets

## February 2025
* Added [/snippets](/snippets) for social media posts
* Migrated bookmarks and /links to snippets.

## January 2025
* Added more pages about me. Focusing on publishing goals, values and purpose. 

## December 2024
* Added page for newsletters I'm subscribed to [/newsrolls](/newsroll)
 
## July 2024
* Added /links page for all the things I find interesting on my travels.
* Added devlogs and first post
* Added RSS feeds for weeknotes and devlogs
* Added new [/feeds](/feeds) page to show all RSS feeds.
* Added new [/now](/now) page

## June 2024
* More refactoring on the blogroll into more specific sections to reduce the number in the "Other Feeds" section.
* Added /contacts page

## April 2024
* Add page for RSS feeds with OPML downloads [/blogroll](/blogroll)
* Add page for Podcasts with OPML downloads [/podroll](/podroll)
* Spit professional and personal contacts on [/contacts](/contacts) page
* Add styling to audio RSS page

## Feb-March 2024

* Audio published to all 2023 posts
* Audio RSS feed at https://www.liamjbennett.me/audio.xml
* Add styling for posts RSS feed with pretty-feed-v3 style
* Add this very change log
* Add Resume generation for more variable content