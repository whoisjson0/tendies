# Changelog

## 2026-12-25

### Playing

- `/play` is one card with your money, your job and a button for the next thing worth doing.
- Most of the game now works through buttons, menus and forms. The typed `$` commands are still there.
- One short shift a day pays a tip of up to 6K. On weekends it's a side gig that needs no job.
- Streak bonuses now start sooner: 5K at 3 days and 20K at 5. The 10, 20 and 60 day bonuses are unchanged. Players already past 3 or 5 days get those at their next clock-in.
- Reactions are gone. Confirmations are buttons, and only the person asked can press them.

### Companies and shares

- Players can sell shares to each other with `/sell`, up to 5 open lots each. Buying still needs an accredited investor and a weekday.
- Owners can take a job posting down with a button or `$closejob`. Anyone waiting gets a no, and staff stay.
- `$accept`, `$fire` and `$closeround` now ask before doing anything.
- A buyout offer pings the owner once a day at most, and a declined bid has to be beaten to be sent again that day.
- New limits: 90% of a company per funding round, 10^15 shares per company, wages of 1T a day, and 2,500 workdays to earn a share grant.

### Servers and setup

- Adding the bot sets up the economy and posts a short welcome.
- Managers get `/settings` for the post channel, daily post, tax, events, stats and printing money.
- The daily post is shorter, and is skipped on days nobody worked.
- The invite no longer asks for Add Reactions and now asks for Use External Emojis. Servers without that one should reauthorize the bot.
- Four new tables, `shifts`, `guild_settings`, `share_listings` and `offer_contacts`, are added automatically at startup. No existing columns change.

### Website

- There is a site in `site/` with a playable demo and a privacy page.
- Merging to `main` publishes it through GitHub Pages, which has to be turned on in the repo settings. The bot's deploy skips it.

### Fixes

- One server that can't close its day no longer stops the bot from starting for the others. A full or broken database still does.
- Huge share counts, wages and totals can no longer break a daily close.
- Names, job titles and headlines written by players can't hide links, ping people or change formatting.
- Very long input and out-of-range ids get a clear answer instead of an error or silence.
- After a buyout, the new owner is no longer asked to review their own job application.
