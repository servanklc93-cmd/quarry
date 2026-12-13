# quarry

[![tests](https://github.com/servanklc93-cmd/quarry/actions/workflows/tests.yml/badge.svg)](https://github.com/servanklc93-cmd/quarry/actions/workflows/tests.yml)

**A web crawler and search engine in pure Python, whose rankings match a production engine score for score.**

Point it at a site and get a search page for it: BM25 ranking, exact phrases,
"did you mean", highlighted snippets. The index is a compact on-disk format of
its own, the crawler follows robots.txt and continues where it stopped. No
dependencies, about 3,000 lines.

![a search with a misspelled word: results, highlights and a suggestion](docs/screenshot.png)

```bash
pip install git+https://github.com/servanklc93-cmd/quarry
quarry crawl https://docs.python.org/3/library/ --max-pages 200
quarry search '"event loop" thread'
quarry serve            # http://127.0.0.1:8310/
```

## Is the ranking right?

A search engine with a subtle scoring bug still returns plausible pages, so
quarry is checked against [Tantivy](https://github.com/quickwit-oss/tantivy),
a Rust library modelled on Lucene. Same documents, same queries, every score
in the top ten compared ([`bench/compare.py`](bench/compare.py)):

| | |
|---|---|
| documents | 14,518 manual pages, 133 MB |
| queries | 1,500: words, phrases, `+required`, `-excluded` |
| queries with a different score | **0** |
| largest relative error | 2.5e-07, the precision of Tantivy's 32-bit floats |

The other parts have references too:

| | compared against |
|---|---|
| stemmer | Snowball's own, all 234,456 words of `/usr/share/dict/words` |
| HTML tokenizer | html5lib, random markup |
| robots.txt | Protego (used by Scrapy), random rules |
| which pages match | a brute-force reading of the query language, after random updates, deletes and merges |
| pruned search | scoring every document |
| spelling candidates | the textbook edit distance on every word |

## The query language

| | |
|---|---|
| `word other` | pages with any of the words, best match first |
| `"exact phrase"` | these words in this order |
| `+word` | must be there |
| `-word`, `-"a phrase"` | must not |
| `site:example.com` | this host and its subdomains |

## How it works

```
 fetch.py ──► tokenizer.py ──► html.py ──► text.py + stem.py
 one request,  tags and text    title, text,   words ─► terms
 hostile       in linear time   links             │
 server                                           ▼
    ▲                                         index.py ──► segment.py + codec.py
    │                                         commits,      one immutable file
 crawl.py ◄── robots.py, url.py               merges        per segment
 queue, politeness,                               │
 resume, refresh                                  ▼
                        server.py, cli.py ◄── search.py ◄── query.py
                        snippet.py, spell.py   BM25, block-max WAND
```

- **The index.** Documents go into immutable segment files, and a commit is
  one atomic rename of the manifest. A test crashes the writer at every
  open, fsync, rename and delete and checks that the index is either the old or the new one.
  Postings are stored in blocks of 128 with a skip table, gaps packed into 0,
  1, 2 or 4 bytes: a little bigger than bit packing, but `array` decodes them
  without a Python loop.
- **Skipping work.** Every block knows the best score it could give.
  [Block-max WAND](https://doi.org/10.1145/2009916.2010048) uses that to jump
  over documents that can't reach the top ten.
- **Did you mean.** The vocabulary is sorted, so neighbours share their first
  letters and the rows of the edit distance table. When no row is within
  reach, a binary search skips every word with that prefix.
- **The crawler.** One thread owns all state and the workers only wait for
  the network, so there are no locks. A page is marked done after the index
  that holds it is on disk; a crash means fetching a few pages again, never
  missing them. It honours `Crawl-delay`, `Retry-After`, `noindex`,
  `nofollow` and canonical links, and `--refresh` asks only for changes.

## Built for a hostile web

A crawler does what strangers' pages tell it to.

- **Private addresses.** Links to `localhost`, a router or a cloud metadata
  service are refused, in every spelling (`0x7f.1`, `::ffff:127.0.0.1`, NAT64).
  The connection goes to the address that was checked, so changing the DNS
  answer in between doesn't help. `--allow-private` turns this off for
  crawling your own network.
- **Resource traps.** Unpacked size is capped while unpacking, so a gzip bomb
  costs a few megabytes at most. A server that sends one byte at a time is cut
  off by a deadline. Depth and pages per site are limited.
- **Broken HTML.** Python's `html.parser` (3.12.7) needs minutes for a page of
  nothing but `<a <a <a`. quarry has its own tokenizer that takes linear time.
- **The search page** escapes everything, runs no scripts, sends a strict
  Content-Security-Policy, and on localhost refuses foreign host names, so a
  website can't read your index through your browser. Terminal output is
  stripped of escape codes.

Please report security problems through a private advisory on GitHub.

## Speed

On the corpus above (Apple M-series, other work running):

| | quarry | Tantivy |
|---|---:|---:|
| top ten | 11.7 ms | 0.35 ms |
| top ten, without pruning | 17.8 ms | |
| indexing 133 MB | 199 s | |
| index size | 98 MB, with the text of every page | |

Python is slower than Rust, and 30 times is about what that costs here. A
whole results page, with snippets and spelling, takes 30 to 130 ms.

## Not there (yet)

- JavaScript: pages that are empty without it have nothing to index
- link analysis such as PageRank; only the text counts
- stemming for languages other than English (accents and case are folded for all)
- sitemaps, PDF, and Windows (the index lock uses `fcntl`)

## Development

```bash
pip install -e ".[dev]"
pytest                                # about 190 tests
python bench/compare.py 1000 500      # documents, queries
```

## License

MIT
