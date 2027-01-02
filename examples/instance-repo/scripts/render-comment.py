#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Render the pull request comment from the preview job's result file.

THIS SCRIPT RUNS IN THE JOB THAT CAN WRITE TO THE PULL REQUEST. The workflow
checks it out from the pull request's BASE commit, so a pull request cannot
change it (the pull request's own copy of this file is not used). Its input is
untrusted: the preview job runs the pull request's code and wrote that file.

So the comment is never taken from the input. The input is data only, and this
script builds every character of the comment from the fixed text below:

* The input must match a strict schema: a size cap, no duplicate keys, exact key
  sets, integers in range, and only kinds from the closed table VOCAB. Anything
  else, and the comment says only that the result could not be read.
* A kind picks a sentence and a fix from VOCAB. The few values that go into a
  sentence are numbers, plain words and ids, each checked against a pattern.
* Names (tab titles, block ids, setting names) are reduced to letters, digits
  and a few plain punctuation marks, cut short, and shown in code spans, where
  nothing is linked or mentioned. A setting name is shown only if it is in
  KNOWN_FIELDS.
* Every fixed sentence is escaped (each ASCII punctuation mark gets a backslash)
  so that no link, mention, issue reference or HTML can form.
* Links come from the workflow run, never from the input.

Usage: render-comment.py --in FILE --out FILE [--run-url URL]
The output file is created new (never over an existing file or a symlink).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from typing import Any, NoReturn

MARKER_PREFIX = "<!-- reach-around-preview"
REPO = re.compile(r"[A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100}")
WORKFLOW = re.compile(r"[A-Za-z0-9 ._-]{1,60}")
PREVIEW_RESULTS = frozenset({"success", "failure", "cancelled", "skipped"})
STATUS_CHECK = frozenset({0, 1, 2, 3})
STATUS_BUILD = frozenset({0, 1, 2, 3})
STATUS_REPO = frozenset({0, 1, 3})
MAX_REPO_FILES = 10
MAX_INPUT = 65536
MAX_BODY = 20000
MAX_ERRORS = 100
MAX_CHANGES = 50
MAX_NAME = 40

# --- generated from reach_around.checkvocab and the config schema by ---------
# --- tests/test_check_renderer.py (it fails if this block drifts) ---
VOCAB: dict[str, tuple[str, str]] = {
    "missing": (
        "is missing",
        "Add the missing setting. The settings are listed in docs/config.md "
        "in the Reach Around repository.",
    ),
    "unknown_setting": (
        "is not a setting Reach Around knows",
        "Check the spelling, or delete the line. Allowed settings are "
        "in docs/config.md in the Reach Around repository.",
    ),
    "empty": ("is empty", "Write something, or delete the line."),
    "too_short": ("is too short (at least {limit} characters)", "Make it longer."),
    "too_long": ("is too long (at most {limit} characters)", "Shorten it."),
    "too_few_items": ("needs at least {limit} item(s)", "Add an entry to the list."),
    "too_many_items": ("has too many items (at most {limit})", "Remove some entries."),
    "id_shape": (
        "must be lowercase letters, digits and hyphens only",
        "Use only lowercase letters, digits and hyphens, starting with a "
        "letter or digit, at most 40 characters (for example my-link).",
    ),
    "bad_shape": (
        "is not written in an allowed form",
        "See docs/config.md in the Reach Around repository for the form.",
    ),
    "not_in_choices": (
        "must be one of: {words}",
        "Change it to one of those words, written exactly like that.",
    ),
    "not_text": ("should be text", "Write it as text; put quotes around it if needed."),
    "not_number": ("should be a number", "Write just the number, without quotes."),
    "not_ordinary_number": (
        "should be an ordinary number",
        "Write a plain number such as 0.4.",
    ),
    "not_bool": ("should be true or false", "Write true or false, without quotes."),
    "not_list": (
        "should be a list",
        'Write one entry per line, each starting with "- ".',
    ),
    "not_group": (
        "should be a group of settings (name: value lines), not a single value",
        "Write the settings on indented lines under its name.",
    ),
    "not_block": (
        "is not a block: should be a group of settings (name: value lines), "
        "not a single value",
        "Each block starts with an id and a title, then its other settings.",
    ),
    "number_gt": ("must be more than {limit}", "Change the number to fit."),
    "number_ge": ("must be at least {limit}", "Change the number to fit."),
    "number_lt": ("must be less than {limit}", "Change the number to fit."),
    "number_le": ("must be at most {limit}", "Change the number to fit."),
    "not_allowed": (
        "has a value that is not allowed",
        "See docs/config.md in the Reach Around repository for what it accepts.",
    ),
    "url_scheme": (
        "the web address must start with https://",
        "Write the full address, for example https://example.com/page.",
    ),
    "url_host": (
        "the web address needs a site name",
        "Write the full address, for example https://example.com/page.",
    ),
    "url_credentials": (
        "the web address must not contain a user name or password",
        "Remove everything before the @ sign. Never put a password in a link.",
    ),
    "url_chars": (
        "the web address has a space or a hidden character",
        "Remove it. Copy the address again from the browser.",
    ),
    "url_invalid": (
        "the web address is too long or not valid",
        "Copy the address again from the browser address bar.",
    ),
    "tab_link_form": (
        "the link to another tab is not written correctly",
        "Write tab: and the tab id, for example tab:links.",
    ),
    "tab_link_affiliate": (
        "a link to another tab cannot be marked as an affiliate link",
        "Set affiliate to false, or link to a web address.",
    ),
    "date_form": ("the date must be written YYYY-MM-DD", "Write it like 2027-03-01."),
    "date_order": (
        "the end date is before the start date",
        "Swap the dates or correct one of them.",
    ),
    "alt_without_image": (
        "a picture description needs a picture",
        "Add an image line, or delete image_alt.",
    ),
    "timezone": (
        "this is not a time zone name Reach Around knows",
        "Use a name like America/New_York or Europe/Paris.",
    ),
    "space_edge": (
        "starts or ends with a space",
        "Delete the extra space at the start or end.",
    ),
    "hidden_chars": (
        "contains a hidden or control character",
        "Retype the text by hand instead of pasting it.",
    ),
    "image_source": (
        "must be a web address starting with https:// or a path to a "
        "picture in this repository",
        "Put the picture in the media folder and write media/photo.png, "
        "or paste a full https:// address.",
    ),
    "image_path": (
        "must be a path to a picture file in this repository",
        "Write a relative path such as media/photo.png, with a picture "
        "file ending, and no .. or leading /.",
    ),
    "color": (
        "is not a color",
        "Use a hex color such as #1a2b3c, or a plain color name.",
    ),
    "length": (
        "is not a length",
        "Write a number with a unit, such as 560px or 35rem.",
    ),
    "font": (
        "is not an allowed font",
        "Use a system font name, or a font file kept in this repository.",
    ),
    "style_value": (
        "is not an allowed style value",
        "Use a plain value only: no url(), braces, semicolons or new lines.",
    ),
    "color_name": (
        "has a color name Reach Around does not know",
        "See the list of color names under theme in docs/config.md in the "
        "Reach Around repository.",
    ),
    "name_for_kind": (
        "the name setting does not fit the chosen kind",
        "Set name only when the kind is other, and always then.",
    ),
    "as_of_count": (
        "as_of is set without a count",
        "Add the count line, or delete as_of.",
    ),
    "count_needs_date": (
        "a number you type in needs an as_of date",
        "Add as_of with the day you read the number, like 2027-03-01.",
    ),
    "as_of_early": (
        "the as_of date is before 2000-01-01",
        "Write the day you read the number, like 2027-03-01.",
    ),
    "as_of_future": (
        "the as_of date for {ident} is more than a day in the future",
        "Write the day you read the number, like 2027-03-01.",
    ),
    "cutover_early": (
        "the cutover date is before 2000-01-01",
        "Write the UTC day the site went live, like 2026-11-08.",
    ),
    "cutover_far": (
        "the cutover date is more than a year in the future",
        "Write the UTC day the site went live, like 2026-11-08, or remove it.",
    ),
    "cutover_unset": (
        "no cutover date is set",
        "Once the switch is verified, add cutover_date with that UTC "
        "day, like 2026-11-08, and redeploy.",
    ),
    "staging_indexable": (
        "this staging config leaves the site open to search engines",
        "Under page, set noindex: true in the staging config before "
        "the staging route goes public.",
    ),
    "cutover_future": (
        "the cutover date is in the future (UTC), so the kit does not show it yet",
        "Correct the date, or leave it until the day arrives.",
    ),
    "stale_number": (
        "the number for {ident} is {limit} days old, past its stale limit",
        "Read it again and update the count and its as_of date, or remove it.",
    ),
    "stale_hand_kept": (
        "the hand-kept number for {ident} is {limit} days old, past its stale limit",
        "Read it again and update the count and its as_of date, or "
        "import it with reach-around counts import. See reach-around "
        "counts stale.",
    ),
    "numbers_invalid": (
        "the numbers file could not be read or is not valid",
        "Run reach-around build to see the exact problem, or restore the file.",
    ),
    "profile_card_empty": (
        "the profile card is empty",
        "Add tags or a button, or delete profile_card.",
    ),
    "site_nav_current": (
        "more than one site_nav item is marked current",
        "Keep current: true on one item, the site this page belongs to.",
    ),
    "site_nav_off": (
        "the site_nav bar and footer line are both turned off",
        "Turn header or footer back on, or delete site_nav.",
    ),
    "support_crypto_in_tab": (
        "a crypto block sits in a tab while the support page is set",
        "Move the crypto block to support.blocks; the addresses live in one place.",
    ),
    "support_crypto_twice": (
        "the support page has more than one crypto block",
        "Keep one crypto block and list every coin in it.",
    ),
    "support_blocks": (
        "the support page has a block type it does not take",
        "Use crypto, text or divider blocks; no links, images or email here.",
    ),
    "support_qr": (
        "a support coin names a QR image",
        "Remove qr; the page shows the address with a copy button.",
    ),
    "support_plain": (
        "support text has a control, hidden or bidirectional character",
        "Retype the text with plain characters.",
    ),
    "support_address_like": (
        "support text has something that looks like an address, or a non-ASCII letter",
        "Addresses go in a crypto coin only; use plain ASCII words in the text.",
    ),
    "support_markup": (
        "support text has a link, image, HTML or URI scheme",
        "Use plain words; the support page takes no links in its text.",
    ),
    "support_tab_id": (
        "a tab uses the id support, which the support page needs for /support/",
        "Rename the tab, or delete the support section.",
    ),
    "db_setting": (
        "the database setting is not right",
        "Set dsn_env to REACH_AROUND_DSN. Never put the password itself there.",
    ),
    "crypto_address": (
        "the crypto address has the wrong length or characters",
        "Copy the address again from your wallet.",
    ),
    "email_address": (
        "the email address is not a plain address",
        "Write one address such as name@example.com.",
    ),
    "spelled_address": (
        "the spelled-out address is not allowed",
        "Use a short word with no spaces, @ or dots.",
    ),
    "note_address": (
        "the note contains an address",
        "Remove the address from the note.",
    ),
    "platforms_id_long": (
        "the block id is too long for a platforms block",
        "Shorten the block id.",
    ),
    "live_channel": (
        "the live channel is not a plain channel name",
        "Write only the channel name, not a web address.",
    ),
    "live_players": (
        "the live block does not list both twitch and kick once each",
        "List one twitch player and one kick player.",
    ),
    "live_host": (
        "the web address is not on that platform's own site",
        "Use an https address on the platform's own site, with no port.",
    ),
    "live_note": (
        "the fediverse note is not plain text",
        "Use a few plain words with no link, address or markup.",
    ),
    "live_layout": (
        "a live block needs page_layout: tabs",
        "Set page_layout to tabs, or remove the live block.",
    ),
    "live_count": ("the site has more than one live block", "Keep one live block."),
    "live_also_on_twice": (
        "also_on lists a platform more than once",
        "List each platform once.",
    ),
    "placeholder": (
        "has a { } placeholder that is not allowed",
        "Only {tab}, {creator} and {site} may appear in braces.",
    ),
    "no_html": (
        "contains HTML characters (< or >)",
        "Write plain text; the page adds any formatting itself.",
    ),
    "kit_manual_date": (
        "a number you type in needs an as_of date",
        "Add as_of with the day you read the number, like 2027-03-01.",
    ),
    "kit_counts_value": (
        "a number read from the counts file cannot also have a value or as_of",
        "Delete value and as_of, or change source to manual.",
    ),
    "kit_gate_off": (
        "the kit has partners, case studies, packages, rates, "
        "engagement, testimonials, demographics or a disclosure, which "
        "need the gate",
        "Set features.kit_gate to true, or remove those entries.",
    ),
    "kit_unlock_link": (
        "unlock_link: true is not available yet (the emailed unlock link is not built)",
        "Set unlock_link to false or remove it.",
    ),
    "kit_recent_post_threads_only": (
        "reposts and quotes can only be set for a Threads post",
        "Delete reposts and quotes, or change platform to threads.",
    ),
    "kit_recent_post_youtube": (
        "YouTube recent post figures stay out of the public kit",
        "Remove this recent post, or use another platform.",
    ),
    "kit_pdf_image_format": (
        "the picture must be a PNG or JPEG so it can go in the PDF",
        "Use a .png, .jpg or .jpeg file.",
    ),
    "kit_pdf_image_count": (
        "the kit has more pictures than the PDF can hold",
        "Remove some of the photo, partner logos and case-study thumbnails.",
    ),
    "kit_gender_total": (
        "the male and female percentages do not add up to 100",
        "Change male and female so they total 100.",
    ),
    "kit_age_total": (
        "the age percentages in one column do not add up to 100",
        "Change the all, male and female columns so each totals 100.",
    ),
    "kit_threads_cities": (
        "Threads demographics cannot list cities",
        "Remove the cities list.",
    ),
    "kit_youtube_demographics": (
        "YouTube Analytics demographics are not allowed in the media kit",
        "Remove this demographics row; they stay in the internal dashboard.",
    ),
    "kit_period_needed": (
        "figures need a period and an as_of date",
        "Add period_start, period_end and as_of, written like 2027-03-01.",
    ),
    "kit_period_order": (
        "the period ends before it starts",
        "Set period_end on or after period_start.",
    ),
    "kit_period_too_long": (
        "the period is longer than the limit",
        "Use a period of 366 days or fewer.",
    ),
    "kit_as_of_before_period": (
        "as_of is before the period ends",
        "Set as_of on or after period_end.",
    ),
    "kit_live_platform": (
        "a live row takes twitch or kick only",
        "Set platform to twitch or kick.",
    ),
    "kit_live_twice": (
        "a live platform is listed more than once",
        "Keep one live row for each platform.",
    ),
    "kit_section_keys": (
        "a section lists a figure Reach Around does not know, or lists one twice",
        "List each figure once, using the names in docs/config.md in "
        "the Reach Around repository.",
    ),
    "kit_section_headline": (
        "the headline is not one of the figures the section shows",
        "Pick a headline from the section's own figures.",
    ),
    "kit_section_twice": (
        "a platform has more than one section",
        "Give each section its own account to tell them apart.",
    ),
    "kit_counts_metric_twice": (
        "a platform has more than one number read from the counts file",
        "Keep one counts number for each platform.",
    ),
    "kit_estimate_needs_poll": (
        "show_estimate needs a poll block",
        "Add audience_summary.poll, or set show_estimate to false.",
    ),
    "kit_peak_below_average": (
        "the peak viewer count is below the average",
        "Set peak_ccv to at least avg_ccv.",
    ),
    "kit_metric_label_twice": (
        "a platform has the same number label more than once",
        "Give each number on a platform its own label.",
    ),
    "kit_metric_twice": (
        "the same platform and label are listed more than once",
        "Give each number its own platform and label pair.",
    ),
    "kit_platform": (
        "the platform name is not one Reach Around knows",
        "Use a platform name from the platforms block; see "
        "docs/config.md in the Reach Around repository.",
    ),
    "kit_only_source": (
        "a count source with show_on_hub: false has no kit number to feed",
        "Add a kit metric with source: counts for the same platform, "
        "or remove show_on_hub: false.",
    ),
    "kit_only_item_id": (
        "a count source with show_on_hub: false is keyed by an item id",
        "Key it by the platform name (such as twitch), the way the kit reads it.",
    ),
    "kit_metrics_deprecated": (
        "is deprecated and planned for removal in v0.4.0",
        "Use kit.sections for platform cards and keep counts "
        "in numbers.sources, hand-kept.json (reach-around kit "
        "measure add), kit.live, kit.fediverse or "
        "kit.channels. See docs/kit.md.",
    ),
    "kit_analytics_stats_deprecated": (
        "is deprecated and planned for removal in v0.4.0",
        "Use kit.sections with collected figures from "
        "numbers.history_file or hand-kept.json "
        "(reach-around kit measure add), or kit.live, "
        "kit.fediverse and kit.channels. See "
        "docs/kit.md.",
    ),
    "kit_engagement_deprecated": (
        "is deprecated and planned for removal in v0.4.0",
        "Use kit.sections with kit.live, kit.fediverse, "
        "kit.channels or hand-kept.json (reach-around kit "
        "measure add) for platform measures. See "
        "docs/kit.md.",
    ),
    "robots": (
        "the robots setting is not allowed",
        "See robots in docs/config.md in the Reach Around repository.",
    ),
    "duplicate_id": (
        'the id "{ident}" is used more than once',
        "Give every tab, block and link its own id.",
    ),
    "duplicate_id_unnamed": (
        "an id is used more than once",
        "Give every tab, block and link its own id.",
    ),
    "reserved_id": (
        'the id "profile-media-kit" is reserved for the profile card button',
        "Rename the block that uses it.",
    ),
    "tab_missing": (
        "links to a tab that does not exist",
        "Write tab: and one of your tab ids ({words}).",
    ),
    "hop_label_empty": (
        "the hop label is empty",
        "Write a short name for this site, with lowercase letters, digits and hyphens.",
    ),
    "hop_label_length": ("the hop label is too long", "Use at most 30 characters."),
    "hop_label_case": (
        "the hop label has capital letters",
        "Use lowercase letters only.",
    ),
    "hop_label_chars": (
        "the hop label has characters that are not allowed",
        "Use only a-z, 0-9 and hyphens.",
    ),
    "hop_label_reserved": (
        "the hop label is a name the collector keeps",
        "Pick another hop label.",
    ),
    "hop_internal_needs_label": (
        "an internal link needs a hop label",
        "Set analytics.hop_label, or remove internal: true.",
    ),
    "hop_internal_needs_other_site": (
        "an internal link must point to a site you list",
        "List the link's host in analytics.other_sites, or remove internal: true.",
    ),
    "hop_h_query_present": (
        "the link already has an h query parameter",
        "Remove the h parameter from the link; it is never overwritten.",
    ),
    "link_internal_affiliate": (
        "an internal link cannot be an affiliate link",
        "Remove affiliate or internal from this link.",
    ),
    "link_internal_tab": (
        "a tab: link already stays on this site",
        "Write tab: and the tab id, for example tab:links.",
    ),
    "kit_estimate_chars": (
        "an estimate line has characters that are not allowed",
        "Use words, spaces, basic punctuation and a year only.",
    ),
    "kit_analytics_duplicate": (
        "a platform is listed more than once in the analytics rows",
        "List each platform once.",
    ),
    "redirect_source_length": (
        "a redirect source is too long",
        "Use at most 200 characters.",
    ),
    "redirect_source_root": (
        "a redirect source must be a root-relative path",
        "Start the source with a slash, for example /old/page.",
    ),
    "redirect_source_double_slash": (
        "a redirect source has a double slash",
        "Use single slashes between the parts of the path.",
    ),
    "redirect_source_query": (
        "a redirect source has a query or fragment",
        "Remove the ? or # part; redirects match paths only.",
    ),
    "redirect_source_dot_segments": (
        "a redirect source has a . or .. part",
        "Remove the dot segments from the path.",
    ),
    "redirect_source_host": (
        "a redirect source names a host",
        "Write the path only, starting with a slash.",
    ),
    "redirect_source_trailing_slash": (
        "a redirect source ends with a slash",
        "Remove the trailing slash.",
    ),
    "redirect_source_chars": (
        "a redirect source has characters that are not allowed",
        "Use letters, digits, dot, underscore, tilde, hyphen and slash only.",
    ),
    "redirect_target_dot_segments": (
        "a redirect target has a . or .. part",
        "Remove the dot segments from the target path.",
    ),
    "redirect_target_host": (
        "a redirect target starts with two slashes",
        "Write a path that starts with one slash.",
    ),
    "redirect_target_path": (
        "a redirect target is not a root-relative path",
        "Start the target with a slash, then use letters, "
        "digits, dot, underscore, tilde, hyphen and slash only.",
    ),
    "redirect_conflict": (
        "two redirect rules claim the same source",
        "Keep one rule for each source.",
    ),
    "privacy_controller_and_contact_missing": (
        "the privacy notice needs a controller name and a contact",
        "Set privacy.controller_name and "
        "privacy.contact, or turn off the kit "
        "gate and alerts.",
    ),
    "privacy_contact_missing": (
        "the privacy notice needs a contact",
        "Set privacy.contact, or turn off the kit gate and alerts.",
    ),
    "privacy_controller_missing": (
        "the privacy notice needs a controller name",
        "Set privacy.controller_name, or turn off the kit gate and alerts.",
    ),
    "spoke_page_url_missing": (
        "a spoke page needs page.url",
        "Set page.url to your https address, for example https://example.com.",
    ),
    "page_url_origin": (
        "page.url must be a bare https address",
        "Write only the origin, for example https://example.com, with no path.",
    ),
    "spoke_featured_link": (
        "a spoke page cannot feature a link",
        "Remove page.featured, or feature the link on the home page.",
    ),
    "spoke_route_segment": (
        "a spoke page cannot take the analytics route",
        "Rename the tab or change analytics.route.",
    ),
    "spoke_no_group_style": (
        "a spoke page cannot set a style or collapse",
        "Remove style and collapsed from the spoke tab.",
    ),
    "spoke_link_count": (
        "a spoke page needs at least one link",
        "Add at least one link to the spoke tab.",
    ),
    "channel_field_not_taken": (
        "a channel entry has a figure its platform does not take",
        "Remove the figure, or move it to a platform that takes it.",
    ),
    "channel_url_missing": (
        "a PeerTube or Lemmy channel entry has no url",
        "Add the public page address as url, so the counts can be re-checked.",
    ),
    "channel_no_figure": (
        "a channel entry has no figure",
        "Add at least one figure that its platform takes.",
    ),
    "numbers_analytics_twice": (
        "more than one YouTube or Instagram source has analytics turned on",
        "Keep analytics: true on one source for each of them.",
    ),
    "numbers_fediverse_empty": (
        "the numbers fediverse list is empty",
        "List at least one source, or remove the fediverse key.",
    ),
    "instagram_analytics_user_id": (
        "an Instagram source has analytics turned on but no user_id",
        "Add user_id (the numeric account id), or turn analytics off.",
    ),
    "spoke_layout_stack": (
        "a spoke page needs page.layout set to stack",
        "Set page.layout: stack.",
    ),
    "watch_group_spoke": (
        "the Watch group cannot be a spoke page",
        "Keep the Watch group on the home screen.",
    ),
    "watch_group_collapsed": (
        "the Watch group cannot be collapsed",
        "Remove collapsed from the Watch group.",
    ),
    "spoke_path_reserved": (
        "a spoke tab uses a reserved path",
        "Rename the spoke tab; its id is its address.",
    ),
    "turnstile_key_without_beacon": (
        "a turnstile site key requires bot_check to be turnstile or both",
        "Select turnstile or both for bot_check, or remove the key.",
    ),
    "bot_check_conflict": (
        "turnstile_beacon conflicts with bot_check",
        "Remove turnstile_beacon or set bot_check to turnstile.",
    ),
    "bot_check_needs_token": (
        "bot_check requires analytics.beacon_token: true",
        "Set analytics.beacon_token to true or turn off bot_check.",
    ),
    "turnstile_key_form": (
        "the turnstile site key has the wrong form",
        "Use 16 to 64 letters, digits, hyphen or underscore.",
    ),
    "count_opted_out_needs_measurement": (
        "count_opted_out requires analytics.page_views or features.click_tracking",
        "Turn on page_views or features.click_tracking, or turn off count_opted_out.",
    ),
    "count_opted_out_notice": (
        "count_opted_out needs its privacy notice (not available yet)",
        "Turn off count_opted_out until its privacy notice is available.",
    ),
    "turnstile_needs_protection": (
        "bot_check requires analytics.page_views or features.click_tracking",
        "Turn on page_views or features.click_tracking, or change bot_check.",
    ),
    "font_license_needs_font": (
        "a license text needs a custom font file",
        "Set a custom font in fonts.body or fonts.heading, or remove fonts.license.",
    ),
    "forbidden_file": (
        "is a file that must not be committed",
        "Remove it from the repository (git rm --cached) and keep it "
        "private. If it held a real secret, revoke the secret first.",
    ),
    "file_alias": (
        "the file uses an alias (a * reference)",
        "Write the value out where it is used; aliases and anchors are not allowed.",
    ),
    "file_anchor": (
        "the file uses an anchor (an & label)",
        "Write the value out where it is used; aliases and anchors are not allowed.",
    ),
    "file_merge": (
        "the file uses a merge key (<<)",
        "Write the settings out in full; merge keys are not allowed.",
    ),
    "file_duplicate": (
        "the file has a setting written twice",
        "Keep one of the two lines and delete the other.",
    ),
    "file_key_type": (
        "the file has a setting name that is not plain text",
        "Use a plain word as the setting name.",
    ),
    "file_nesting": (
        "the file is nested too deeply",
        "Flatten the lines; a config never needs this many levels.",
    ),
    "file_too_large": (
        "the file is too large (the limit is 1 MB)",
        "Keep pictures in the media folder and out of site.yaml.",
    ),
    "file_not_utf8": (
        "the file is not UTF-8 text",
        "Save the file again as UTF-8 text.",
    ),
    "file_empty": (
        "the file is empty",
        "Copy the starter site.yaml back and edit that.",
    ),
    "file_symlink": (
        "the file is a symbolic link, which is not followed",
        "Commit the real file in its place.",
    ),
    "file_not_regular": (
        "the file is not a regular file",
        "Use a normal file named site.yaml.",
    ),
    "file_unreadable": (
        "the file could not be read",
        "Check that the file exists at this path and is committed.",
    ),
    "file_tag": (
        "the file uses a YAML tag (a ! label), which is not allowed",
        "Remove the tag and write the plain value.",
    ),
    "file_yaml": (
        "the file is not valid YAML",
        "Check the indentation and the colons near this line; every setting "
        "is written name: value.",
    ),
    "check_failed": (
        "the config could not be checked",
        "Compare it with the starter site.yaml and docs/config.md in the "
        "Reach Around repository.",
    ),
}
KNOWN_FIELDS: frozenset[str] = frozenset(
    [
        "about",
        "access_token_env",
        "account",
        "account_id",
        "acct",
        "active_users_month",
        "actor",
        "address",
        "affiliate",
        "ages",
        "ai",
        "ai_crawlers",
        "alerts",
        "all",
        "allow_all",
        "allow_gated_to_hosted",
        "allowed_hosts",
        "also_on",
        "alt",
        "always",
        "analytics",
        "api_key_env",
        "apple_touch_icon",
        "as_of",
        "at",
        "audience_summary",
        "auto_refresh",
        "avatar",
        "avg_ccv",
        "avg_other_platforms",
        "avg_watch_seconds",
        "background",
        "background_dim",
        "bar",
        "beacon_token",
        "beacons",
        "block",
        "blocks",
        "body",
        "boosts",
        "bot_check",
        "brand",
        "bundle_discount",
        "button",
        "button_style",
        "card",
        "case_studies",
        "channel",
        "channel_id",
        "channels",
        "chip",
        "cities",
        "click_tracking",
        "clicks",
        "client_id_env",
        "client_key_env",
        "client_secret_env",
        "coin",
        "coins",
        "collapsed",
        "colors",
        "column_width",
        "columns",
        "comments",
        "consulting_url",
        "contact",
        "controller_name",
        "copy_link",
        "copyright",
        "count",
        "count_opted_out",
        "countries",
        "counts",
        "creator",
        "credit",
        "credit_text",
        "cta",
        "ctl",
        "currency",
        "current",
        "cutover_date",
        "deals",
        "default",
        "delivered",
        "demographics",
        "density",
        "description",
        "disclosure",
        "dot",
        "downloads",
        "dpa_note",
        "dsn_env",
        "email",
        "enabled",
        "endpoint",
        "engagement",
        "estimate",
        "events",
        "favicon",
        "favorites",
        "featured",
        "features",
        "fediverse",
        "fediverse_note",
        "female",
        "field",
        "followers",
        "followers_30_day_percent",
        "followers_gained",
        "fonts",
        "foot",
        "footer",
        "format",
        "frame",
        "frame_classes",
        "frame_l3_max",
        "frame_motion",
        "gender",
        "geo_level",
        "handle",
        "handle_env",
        "head",
        "header",
        "heading",
        "headline",
        "hero",
        "hide_if_empty",
        "high",
        "history_file",
        "hop_label",
        "host",
        "hours",
        "hours_streamed_per_week",
        "hours_watched",
        "icon",
        "id",
        "image",
        "image_alt",
        "imported_history",
        "imported_history_public",
        "in_total",
        "included",
        "input",
        "inquiry",
        "insights",
        "intent",
        "interactions",
        "internal",
        "intro",
        "invite",
        "item",
        "items",
        "key",
        "key_env",
        "kick",
        "kicker",
        "kind",
        "kit",
        "kit_alias",
        "kit_gate",
        "label",
        "layout",
        "lead_retention_days",
        "license",
        "likes",
        "lines",
        "link",
        "links",
        "live",
        "live_badges",
        "local",
        "login",
        "logo",
        "low",
        "male",
        "markdown",
        "mascot",
        "mascot_opacity",
        "mascot_position",
        "mascot_size",
        "matrix",
        "max",
        "max_output_tokens",
        "max_per_minute",
        "max_table_age_days",
        "metric",
        "metrics",
        "min_booking",
        "mode",
        "model",
        "modifiers",
        "monthly_cap_usd",
        "multiplier",
        "name",
        "network",
        "noindex",
        "noindex_paths",
        "note",
        "numbers",
        "open",
        "other_sites",
        "output",
        "owner_supplied",
        "page",
        "page_layout",
        "page_title",
        "page_views",
        "partners",
        "path",
        "paths",
        "peak_ccv",
        "per_call_cap_usd",
        "percentage",
        "period_end",
        "period_start",
        "pgp_fingerprint",
        "photo",
        "platform",
        "players",
        "poll",
        "posts",
        "price",
        "price_per_mtok",
        "price_text",
        "privacy",
        "profile_card",
        "profile_url",
        "providers",
        "public_pdf",
        "public_stats",
        "public_url",
        "pushover_token_env",
        "pushover_user_env",
        "qr",
        "quote",
        "quote_retention_days",
        "quotes",
        "radius",
        "range",
        "rate",
        "rate_card",
        "rates",
        "raw_keep_days",
        "recent_posts",
        "redirects",
        "reference",
        "refresh_within_days",
        "rel_me",
        "replies",
        "reposts",
        "respondents",
        "retain_days",
        "retain_warn_days",
        "retention_days",
        "reveal",
        "robots",
        "room",
        "route",
        "schedule",
        "screen",
        "sections",
        "services",
        "share_image",
        "show",
        "show_estimate",
        "show_from",
        "show_mean",
        "show_on_hub",
        "show_until",
        "site_nav",
        "sitemap",
        "socials",
        "source",
        "sources",
        "spell",
        "spoke",
        "src",
        "stale_days",
        "stat",
        "stats",
        "status",
        "store",
        "store_path",
        "style",
        "subscribers",
        "subtitle",
        "support",
        "synced_with",
        "tab",
        "tabs",
        "tags",
        "target",
        "testimonials",
        "text",
        "theme",
        "theme_color",
        "thumbnail",
        "thumbnails",
        "tile",
        "timezone",
        "title",
        "title_template",
        "token_expires",
        "turnstile_beacon",
        "turnstile_site_key",
        "turnstile_storage_note",
        "twitch",
        "unique_chatters",
        "unique_viewers",
        "unit",
        "unlock_link",
        "url",
        "user",
        "user_id",
        "valid_days",
        "value",
        "version",
        "views",
        "visitor_email",
        "vods",
        "watch",
        "watch_time_hours",
        "window",
        "youtube",
        "youtube_stats",
    ]
)
# --- end generated -----------------------------------------------------------

OPS = frozenset(
    {
        "tab_added",
        "tab_removed",
        "tab_settings",
        "block_added",
        "block_changed",
        "block_removed",
        "blocks_reordered",
        "settings_changed",
    }
)
NOTES = frozenset({"compare_failed"})
NAME_EXTRA = frozenset(" -._,!?:()+'")
WORD = re.compile(r"[A-Za-z0-9_-]{1,20}")
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
RUN_URL = re.compile(
    r"https://github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/actions/runs/[0-9]{1,20}"
)
FIELD_TOKEN = re.compile(
    r"\.?(?:(?P<name>[a-z][a-z0-9_]*)|\[(?P<index>[0-9]{1,4})\]"
    r"|\(unknown setting(?: #(?P<pos>[0-9]{1,4}))?\))"
)
ASCII_PUNCT = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")


class Invalid(Exception):
    """The input does not match the schema."""


def fail(message: str) -> NoReturn:
    print(f"render-comment: {message}", file=sys.stderr)
    raise SystemExit(2)


# --- reading the input -------------------------------------------------------


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise Invalid("duplicate key")
        out[key] = value
    return out


def _refuse_constant(_: str) -> NoReturn:
    raise Invalid("not a plain number")


def read_json(path: str) -> Any:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise Invalid("cannot open the input") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_INPUT:
            raise Invalid("not a regular file, or too large")
        data = os.read(fd, MAX_INPUT + 1)
    except OSError:
        raise Invalid("cannot read the input") from None
    finally:
        os.close(fd)
    if len(data) > MAX_INPUT:
        raise Invalid("too large")
    try:
        return json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_no_duplicates,
            parse_constant=_refuse_constant,
        )
    except (ValueError, RecursionError):
        raise Invalid("not valid JSON") from None


# --- the schema --------------------------------------------------------------


def is_int(value: Any, low: int, high: int) -> bool:
    return (
        isinstance(value, int) and not isinstance(value, bool) and low <= value <= high
    )


def is_str(value: Any, limit: int) -> bool:
    return isinstance(value, str) and len(value) <= limit


def as_dict(value: Any, required: set[str], optional: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise Invalid("expected an object")
    keys = set(value)
    if not required <= keys or not keys <= required | optional:
        raise Invalid("unexpected keys")
    return value


def as_list(value: Any, limit: int) -> list[Any]:
    if not isinstance(value, list) or len(value) > limit:
        raise Invalid("expected a short list")
    return value


def check_error(raw: Any) -> dict[str, Any]:
    err = as_dict(
        raw,
        {"tab", "block", "field", "kind", "message", "fix"},
        {"line", "limit", "words", "ident"},
    )
    for key in ("tab", "block", "field"):
        if err[key] is not None and not is_str(err[key], 200):
            raise Invalid(key)
    if not isinstance(err["kind"], str) or err["kind"] not in VOCAB:
        raise Invalid("kind")
    # message and fix are the engine's own wording; they are checked for shape
    # and never used, the wording comes from VOCAB.
    if not is_str(err["message"], 400) or not is_str(err["fix"], 400):
        raise Invalid("text")
    if "line" in err and not is_int(err["line"], 1, 10_000_000):
        raise Invalid("line")
    if "limit" in err:
        limit = err["limit"]
        if isinstance(limit, bool) or not isinstance(limit, int | float):
            raise Invalid("limit")
        if not -1e9 < limit < 1e9:
            raise Invalid("limit")
    if "words" in err:
        words = as_list(err["words"], 12)
        if not all(isinstance(w, str) and WORD.fullmatch(w) for w in words):
            raise Invalid("words")
    if "ident" in err and not (
        isinstance(err["ident"], str) and SLUG.fullmatch(err["ident"])
    ):
        raise Invalid("ident")
    return err


def check_change(raw: Any) -> dict[str, Any]:
    rec = as_dict(raw, {"op", "tab", "block", "names", "other"}, set())
    if not isinstance(rec["op"], str) or rec["op"] not in OPS:
        raise Invalid("op")
    for key in ("tab", "block"):
        if rec[key] is not None and not is_str(rec[key], 200):
            raise Invalid(key)
    names = as_list(rec["names"], 20)
    if not all(isinstance(n, str) and n in KNOWN_FIELDS for n in names):
        raise Invalid("names")
    if not isinstance(rec["other"], bool):
        raise Invalid("other")
    return rec


def check_report(raw: Any) -> dict[str, Any]:
    rep = as_dict(
        raw,
        {"valid", "file", "errors", "error_count"},
        {
            "tabs",
            "blocks",
            "changes",
            "change_records",
            "more_changes",
            "note",
            "warnings",
        },
    )
    if not isinstance(rep["valid"], bool) or not is_str(rep["file"], 100):
        raise Invalid("report")
    rep["errors"] = [check_error(e) for e in as_list(rep["errors"], MAX_ERRORS)]
    if rep["error_count"] != len(rep["errors"]) or isinstance(rep["error_count"], bool):
        raise Invalid("error_count")
    if rep["valid"] != (len(rep["errors"]) == 0):
        raise Invalid("valid and errors disagree")
    if rep["valid"] != ("tabs" in rep and "blocks" in rep):
        raise Invalid("counts and valid disagree")
    for key in ("tabs", "blocks", "more_changes"):
        if key in rep and not is_int(rep[key], 0, 1_000_000):
            raise Invalid(key)
    if rep["valid"] and rep["tabs"] < 1:
        raise Invalid("a valid config has a tab")
    if "changes" in rep:
        texts = as_list(rep["changes"], MAX_CHANGES)
        if len(texts) != len(rep.get("change_records", texts)):
            raise Invalid("changes disagree")
        if not all(is_str(t, 400) for t in texts):
            raise Invalid("changes")
    if "change_records" in rep:
        rep["change_records"] = [
            check_change(r) for r in as_list(rep["change_records"], MAX_CHANGES)
        ]
    if rep.get("more_changes") and len(rep.get("change_records", [])) != MAX_CHANGES:
        raise Invalid("more_changes without a full list")
    if "note" in rep and (not isinstance(rep["note"], str) or rep["note"] not in NOTES):
        raise Invalid("note")
    if "warnings" in rep:
        # findings that do not fail the check: same shape and vocabulary as errors
        rep["warnings"] = [check_error(w) for w in as_list(rep["warnings"], MAX_ERRORS)]
    return rep


def check_result(raw: Any) -> dict[str, Any]:
    result = as_dict(
        raw,
        {"check_status", "build_status", "check", "repo_status", "repo_files"},
        set(),
    )
    repo = result["repo_status"]
    if not (is_int(repo, 0, 3) and repo in STATUS_REPO):
        raise Invalid("repo_status")
    files = as_list(result["repo_files"], MAX_REPO_FILES)
    if not all(is_str(f, 200) for f in files):
        raise Invalid("repo_files")
    if files and repo != 1:
        raise Invalid("files listed without a failed repository check")
    if not is_int(result["check_status"], 0, 3) or (
        result["check_status"] not in STATUS_CHECK
    ):
        raise Invalid("check_status")
    build = result["build_status"]
    if build is not None and not (is_int(build, 0, 3) and build in STATUS_BUILD):
        raise Invalid("build_status")
    if result["check"] is not None:
        result["check"] = check_report(result["check"])
    return result


def check_relations(result: dict[str, Any], preview_result: str) -> None:
    """The statuses, the report and the workflow's own verdict must agree.

    ``preview_result`` is ``needs.preview.result``: set by GitHub from the job's
    real outcome, not by anything the pull request wrote.
    """
    check_status, build, report = (
        result["check_status"],
        result["build_status"],
        result["check"],
    )
    if result["repo_status"] != 0 and (
        check_status != 3 or build is not None or report is not None
    ):
        raise Invalid("the engine ran although the repository check did not pass")
    if check_status == 0:
        if report is None or not report["valid"]:
            raise Invalid("status 0 needs a valid report")
    elif check_status == 2:
        if report is None or report["valid"]:
            raise Invalid("status 2 needs a report with problems")
    elif report is not None:
        raise Invalid("a check that did not run has no report")
    if build is not None and check_status != 0:
        raise Invalid("no build without a good check")
    good = check_status == 0 and build == 0
    if preview_result == "success" and not good:
        raise Invalid("the job succeeded but the result says otherwise")
    if preview_result == "failure" and good:
        raise Invalid("the job failed but the result says it is ready")
    if preview_result not in {"success", "failure"}:
        raise Invalid("the job did not finish")


# --- building the comment ----------------------------------------------------


def esc(text: str) -> str:
    """Fixed text with every ASCII punctuation mark backslash-escaped."""
    return "".join("\\" + ch if ch in ASCII_PUNCT else ch for ch in text)


def name(value: Any) -> str:
    """A tab title or block id reduced to plain characters, as a code span."""
    text = value if isinstance(value, str) else ""
    kept = "".join(ch for ch in text if ch.isalnum() or ch in NAME_EXTRA)
    kept = " ".join(kept.split())
    if len(kept) > MAX_NAME:
        kept = kept[:MAX_NAME].rstrip() + "..."
    return f"`{kept or '?'}`"


def field(value: Any) -> str | None:
    """A field path as a code span, or None. Only schema names are kept."""
    if not isinstance(value, str) or not value:
        return None
    out = ""
    pos = 0
    while pos < len(value):
        match = FIELD_TOKEN.match(value, pos)
        if match is None:
            return None
        pos = match.end()
        if match["name"] is not None:
            if match["name"] not in KNOWN_FIELDS:
                return None
            out += ("." if out else "") + match["name"]
        elif match["index"] is not None:
            out += f"[{int(match['index'])}]"
        else:
            suffix = f" #{int(match['pos'])}" if match["pos"] else ""
            out += ("." if out else "") + f"(unknown setting{suffix})"
    return f"`{out}`"


def number(value: float) -> str:
    return f"{value:g}"


def words_text(words: list[str]) -> str:
    if len(words) > 1:
        return ", ".join(words[:-1]) + " or " + words[-1]
    return words[0] if words else "the allowed words"


def fill(template: str, err: dict[str, Any]) -> str:
    """A VOCAB text with its parameters, then escaped."""
    limit = err.get("limit")
    values = {
        "limit": "the limit" if limit is None else number(limit),
        "words": words_text(err.get("words", [])),
        "ident": err.get("ident", ""),
    }
    for key, text in values.items():
        template = template.replace("{" + key + "}", text)
    return esc(template)


def problem_line(err: dict[str, Any]) -> str:
    message, fix = VOCAB[err["kind"]]
    parts = []
    if "line" in err:
        parts.append(f"Line {err['line']}")
    if err["tab"] is not None:
        parts.append("Tab " + name(err["tab"]))
    if err["block"] is not None:
        parts.append("block " + name(err["block"]))
    shown = field(err["field"])
    if shown is not None:
        parts.append(("field " if parts else "Setting ") + shown)
    text = fill(message, err)
    if parts:
        return f"{', '.join(parts)}: {text}. Fix: {fill(fix, err)}"
    return f"{text[:1].upper()}{text[1:]}. Fix: {fill(fix, err)}"


def change_line(rec: dict[str, Any]) -> str:
    op = rec["op"]
    tab = "Tab " + name(rec["tab"])
    if op == "tab_added":
        return f"{tab} was added."
    if op == "tab_removed":
        return f"{tab} was removed."
    if op == "tab_settings":
        return f"{tab}: tab settings changed."
    if op == "blocks_reordered":
        return f"{tab}: blocks were reordered."
    if op == "settings_changed":
        names = [f"`{n}`" for n in rec["names"]]
        if rec["other"]:
            names.append("another setting")
        return f"Site settings changed: {', '.join(names)}."
    verb = {
        "block_added": "was added",
        "block_changed": "changed",
        "block_removed": "was removed",
    }[op]
    return f"{tab}: block {name(rec['block'])} {verb}."


def details(report: dict[str, Any] | None) -> list[str]:
    if report is None:
        return []
    lines: list[str] = []
    if report["errors"]:
        count = len(report["errors"])
        lines.append(f"{count} problem{'' if count == 1 else 's'} found:")
        lines.append("")
        lines.extend(
            f"{i}. {problem_line(e)}" for i, e in enumerate(report["errors"], 1)
        )
    elif "tabs" in report and "blocks" in report:
        tabs, blocks = report["tabs"], report["blocks"]
        lines.append(
            f"The config is valid: {tabs} tab{'' if tabs == 1 else 's'} and "
            f"{blocks} block{'' if blocks == 1 else 's'}."
        )
    if report.get("warnings"):
        lines.append("")
        lines.append("Warnings (these do not stop the build):")
        lines.append("")
        lines.extend(f"- {problem_line(w)}" for w in report["warnings"])
    if "change_records" in report or "note" in report:
        lines.append("")
        records = report.get("change_records", [])
        if "note" in report:
            lines.append(
                "Could not compare with the base: its config could not be read."
            )
        elif records:
            lines.append("Changed since the base:")
            lines.extend(f"- {change_line(r)}" for r in records)
            if report.get("more_changes"):
                lines.append(f"- ...and {report['more_changes']} more.")
        else:
            lines.append("No blocks or settings changed.")
    return lines


def link(run_url: str | None) -> list[str]:
    if run_url is not None and RUN_URL.fullmatch(run_url):
        return ["", f"[Run details]({run_url})"]
    return []


def build(result: dict[str, Any] | None, run_url: str | None, marker: str) -> str:
    out = [marker]
    if result is None:
        out += [
            "## The preview result could not be read",
            "",
            "This is a problem with the check, not necessarily with your change.",
            "Nothing is deployed. Open the run details to see what happened.",
        ]
        return "\n".join([*out, *link(run_url)]) + "\n"
    check_status, build_status, report = (
        result["check_status"],
        result["build_status"],
        result["check"],
    )
    if result["repo_status"] == 1:
        out += ["## A file that must not be committed is in this change", ""]
        message, fix = VOCAB["forbidden_file"]
        for i, entry in enumerate(result["repo_files"], 1):
            out.append(f"{i}. File {name(entry)}: {esc(message)}. Fix: {esc(fix)}")
        if not result["repo_files"]:
            out.append(f"A file {esc(message)}. Fix: {esc(fix)}")
        out += [
            "",
            "Nothing was checked or built and nothing is deployed. Remove the file",
            "from this branch and push again; this check runs again after every",
            "push.",
        ]
    elif check_status == 0 and report is not None and build_status == 0:
        out += [
            "## The preview is ready",
            "",
            "Your change is valid and the site builds.",
            "",
        ]
        out += details(report)
        out += [
            "",
            "**Look at it:** open the run details below, download the `preview`",
            "artifact from the Artifacts section, unzip it and open `index.html`.",
            "",
            "Nothing is deployed yet. Merging this pull request into `main` deploys",
            "it, after a reviewer approves.",
        ]
    elif check_status == 0 and report is not None:
        out += ["## The settings are valid, but the site did not build", ""]
        out += details(report)
        out += [
            "",
            "Nothing is deployed. The build stopped for a reason the settings check",
            "cannot see (for example a picture file that is not in the repository).",
            "Open the run details to see which file or setting.",
        ]
    elif check_status == 2:
        out += ["## This change has a problem", ""]
        out += details(report)
        out += [
            "",
            "Nothing was built and nothing is deployed. Edit `site.yaml` on this",
            "branch again; this check runs again after every save. The numbers count",
            "tabs, blocks and list entries from 1.",
        ]
    else:
        out += [
            "## The check could not run",
            "",
            "This is a problem with the check, not with your change. Nothing was",
            "built and nothing is deployed. Open the run details. The usual cause is",
            "an engine version in `engine.lock` that is too old to have the `check`",
            "command.",
        ]
    body = "\n".join([*out, *link(run_url)]) + "\n"
    if len(body) > MAX_BODY:
        body = body[:MAX_BODY].rsplit("\n", 1)[0] + "\n"
    return body


# --- writing the output ------------------------------------------------------


def write_new(path: str, text: str) -> None:
    """Create ``path`` new: not over a file, not through a symlink."""
    parent = os.path.dirname(os.path.abspath(path))
    if os.path.realpath(parent) != parent:
        fail("the output folder is, or sits under, a symbolic link")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags, 0o600)
    except OSError:
        fail("cannot create the output file (it must not exist yet)")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--in", dest="source", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--run-url")
    parser.add_argument(
        "--preview-result",
        required=True,
        choices=sorted(PREVIEW_RESULTS),
        help="needs.preview.result, from the workflow, not from the artifact",
    )
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--workflow", required=True, help="the workflow's name")
    args = parser.parse_args()
    if not REPO.fullmatch(args.repo) or not WORKFLOW.fullmatch(args.workflow):
        fail("--repo or --workflow has characters that are not allowed")
    marker = f"{MARKER_PREFIX} repo={args.repo} workflow={args.workflow} -->"
    try:
        result: dict[str, Any] | None = check_result(read_json(args.source))
        check_relations(result, args.preview_result)
    except Invalid:
        result = None
    write_new(args.out, build(result, args.run_url, marker))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
