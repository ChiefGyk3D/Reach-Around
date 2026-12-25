# SPDX-License-Identifier: Apache-2.0
"""The closed vocabulary of ``reach-around check``.

Every problem ``check`` reports is one ``kind`` from this table plus a few
typed parameters (a number, a list of plain words, an id). The sentence and the
fix are looked up here, never copied from the config file or from pydantic.

The private-instance template ships ``scripts/render-comment.py``, which builds
the pull request comment from the JSON ``check`` writes. It carries its own copy
of this table (it cannot import the engine) and refuses any kind that is not in
it. ``tests/test_check_command.py`` fails if the two copies differ.
"""

from __future__ import annotations

DOCS = "docs/config.md in the Reach Around repository"
SLUG_FIX = (
    "Use only lowercase letters, digits and hyphens, starting with a letter or "
    "digit, at most 40 characters (for example my-link)."
)
URL_FIX = "Write the full address, for example https://example.com/page."
GROUP = "should be a group of settings (name: value lines), not a single value"
TAB_LINK_FIX = "Write tab: and the tab id, for example tab:links."
ALIAS_FIX = "Write the value out where it is used; aliases and anchors are not allowed."
NOT_ALLOWED_FIX = f"See {DOCS} for what it accepts."

# kind -> (sentence, fix). {limit} is a number, {words} a list of plain words
# ("a, b or c"), {ident} an id.
VOCAB: dict[str, tuple[str, str]] = {
    # --- types and limits (pydantic error types)
    "missing": (
        "is missing",
        f"Add the missing setting. The settings are listed in {DOCS}.",
    ),
    "unknown_setting": (
        "is not a setting Reach Around knows",
        f"Check the spelling, or delete the line. Allowed settings are in {DOCS}.",
    ),
    "empty": ("is empty", "Write something, or delete the line."),
    "too_short": (
        "is too short (at least {limit} characters)",
        "Make it longer.",
    ),
    "too_long": ("is too long (at most {limit} characters)", "Shorten it."),
    "too_few_items": ("needs at least {limit} item(s)", "Add an entry to the list."),
    "too_many_items": ("has too many items (at most {limit})", "Remove some entries."),
    "id_shape": ("must be lowercase letters, digits and hyphens only", SLUG_FIX),
    "bad_shape": ("is not written in an allowed form", f"See {DOCS} for the form."),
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
    "not_group": (GROUP, "Write the settings on indented lines under its name."),
    "not_block": (
        "is not a block: " + GROUP,
        "Each block starts with an id and a title, then its other settings.",
    ),
    "number_gt": ("must be more than {limit}", "Change the number to fit."),
    "number_ge": ("must be at least {limit}", "Change the number to fit."),
    "number_lt": ("must be less than {limit}", "Change the number to fit."),
    "number_le": ("must be at most {limit}", "Change the number to fit."),
    "not_allowed": ("has a value that is not allowed", NOT_ALLOWED_FIX),
    # --- custom validators
    "url_scheme": ("the web address must start with https://", URL_FIX),
    "url_host": ("the web address needs a site name", URL_FIX),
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
        TAB_LINK_FIX,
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
        "must be a web address starting with https:// or a path to a picture "
        "in this repository",
        "Put the picture in the media folder and write media/photo.png, or paste "
        "a full https:// address.",
    ),
    "image_path": (
        "must be a path to a picture file in this repository",
        "Write a relative path such as media/photo.png, with a picture file "
        "ending, and no .. or leading /.",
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
        f"See the list of color names under theme in {DOCS}.",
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
        "Once the switch is verified, add cutover_date with that UTC day, "
        "like 2026-11-08, and redeploy.",
    ),
    "staging_indexable": (
        "this staging config leaves the site open to search engines",
        "Under page, set noindex: true in the staging config before the "
        "staging route goes public.",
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
        "Read it again and update the count and its as_of date, or import it with "
        "reach-around counts import. See reach-around counts stale.",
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
    "live_count": (
        "the site has more than one live block",
        "Keep one live block.",
    ),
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
        "the kit has partners, case studies, packages, rates, engagement, "
        "testimonials, demographics or a disclosure, "
        "which need "
        "the gate",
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
        f"List each figure once, using the names in {DOCS}.",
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
        f"Use a platform name from the platforms block; see {DOCS}.",
    ),
    "kit_only_source": (
        "a count source with show_on_hub: false has no kit number to feed",
        "Add a kit metric with source: counts for the same platform, or remove "
        "show_on_hub: false.",
    ),
    "kit_only_item_id": (
        "a count source with show_on_hub: false is keyed by an item id",
        "Key it by the platform name (such as twitch), the way the kit reads it.",
    ),
    "kit_metrics_deprecated": (
        "is deprecated and planned for removal in v0.4.0",
        "Use kit.sections for platform cards and keep counts in numbers.sources, "
        "hand-kept.json (reach-around kit measure add), kit.live, kit.fediverse "
        "or kit.channels. See docs/kit.md.",
    ),
    "kit_analytics_stats_deprecated": (
        "is deprecated and planned for removal in v0.4.0",
        "Use kit.sections with collected figures from numbers.history_file or "
        "hand-kept.json (reach-around kit measure add), or kit.live, kit.fediverse "
        "and kit.channels. See docs/kit.md.",
    ),
    "kit_engagement_deprecated": (
        "is deprecated and planned for removal in v0.4.0",
        "Use kit.sections with kit.live, kit.fediverse, kit.channels or "
        "hand-kept.json (reach-around kit measure add) for platform measures. "
        "See docs/kit.md.",
    ),
    "robots": ("the robots setting is not allowed", f"See robots in {DOCS}."),
    # --- validators that look at the whole config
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
    # --- reason codes of the sanitized validator messages (#1005)
    "hop_label_empty": (
        "the hop label is empty",
        "Write a short name for this site, with lowercase letters, digits and hyphens.",
    ),
    "hop_label_length": (
        "the hop label is too long",
        "Use at most 30 characters.",
    ),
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
        TAB_LINK_FIX,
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
        "Start the target with a slash, then use letters, digits, dot, underscore, "
        "tilde, hyphen and slash only.",
    ),
    "redirect_conflict": (
        "two redirect rules claim the same source",
        "Keep one rule for each source.",
    ),
    "privacy_controller_and_contact_missing": (
        "the privacy notice needs a controller name and a contact",
        "Set privacy.controller_name and privacy.contact, or turn off the kit gate "
        "and alerts.",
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
    # --- the repository check (a file name, never contents)
    "forbidden_file": (
        "is a file that must not be committed",
        "Remove it from the repository (git rm --cached) and keep it private. "
        "If it held a real secret, revoke the secret first.",
    ),
    # --- the file itself
    "file_alias": (
        "the file uses an alias (a * reference)",
        ALIAS_FIX,
    ),
    "file_anchor": ("the file uses an anchor (an & label)", ALIAS_FIX),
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
        "Check the indentation and the colons near this line; every setting is "
        "written name: value.",
    ),
    "check_failed": (
        "the config could not be checked",
        f"Compare it with the starter site.yaml and {DOCS}.",
    ),
}


def join_words(words: list[str]) -> str:
    """``a``, ``a or b``, ``a, b or c``."""
    if len(words) > 1:
        return ", ".join(words[:-1]) + " or " + words[-1]
    return words[0] if words else ""


def number_text(value: float) -> str:
    return f"{value:g}"


def say(
    kind: str,
    *,
    limit: float | None = None,
    words: list[str] | None = None,
    ident: str | None = None,
) -> tuple[str, str]:
    """The sentence and the fix for ``kind`` with its parameters filled in."""
    message, fix = VOCAB[kind]
    values = {
        "limit": "the limit" if limit is None else number_text(limit),
        "words": join_words(words or []) or "the allowed words",
        "ident": ident or "",
    }
    # str.replace, not format: the texts hold literal braces ("{tab}").
    for name, text in values.items():
        message = message.replace("{" + name + "}", text)
        fix = fix.replace("{" + name + "}", text)
    return message, fix
