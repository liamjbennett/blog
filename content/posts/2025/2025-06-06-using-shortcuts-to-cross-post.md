---
author: "liamjbennett"
title: "Using Shortcuts to cross-post - Part 1"
date: "2025-06-06"
description: "Using Shortcuts to cross-post - Part 1"
aliases:
  - /devlog/2025-06-06-devlog-02/
ShowToc: false
ShowBreadCrumbs: false
thumbnail: "/img/main/profile.jpg"
---

One of the elements of me enhancing this blog as a place I spend more of my time, is to start looking at a [POSSE](https://indieweb.org/POSSE) implementation to cross-post my social media posts. Although with a static site that's pretty difficult, so the implementation I've gone for is more posting to all at the same time, using iOS Shortcuts. You'll start to see some of these already at [/snippets](/snippets).

So here is the logic:
1) Select which social media sites to post to;
2) Ask for post text
3) If images shared from share sheet then upload to Dropbox
4) Post to social media sites (separate shortcuts)
5) Get links for each social media post
6) Construct markdown file for snippet (using links to socials in metadata)
7) Use [WorkingCopy](https://workingcopy.app/) to post to site.

I also made heavy use of [Data Jar](https://datajar.app/)

Here are my shortcuts:

[![post to socials](/img/2025/shortcut_01.png)](https://www.icloud.com/shortcuts/158b7f8ec54845f8a5e0dcb817d87cd4)
[![post to mastodon](/img/2025/shortcut_02.png)](https://www.icloud.com/shortcuts/40981e635e914d629dbbddf01455f606)
[![post to Bluesky](/img/2025/shortcut_03.png)](https://www.icloud.com/shortcuts/4c6c4cebb595440f865583532af3d8a1)
