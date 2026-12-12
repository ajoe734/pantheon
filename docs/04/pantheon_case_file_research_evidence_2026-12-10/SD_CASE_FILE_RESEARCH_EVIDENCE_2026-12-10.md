# SD: research evidence in decision case files

Status: step 1 approved by the operator on 2026-12-10; later steps are proposals.
Updated the same day after the step 1 questions were measured (2.3, 2.4, section 4).
Author: Meeting Center coordinator (`e181450a`).
Code read on `origin/dev` `dced98806a`; hosted dev read on 2026-12-10, read-only.

## 0. 給操作者的摘要

案卷到現在還沒有引用過一則有用的研究資料。我們連續修了來源類型、授權、索引，
每一個都是真的缺陷，但都不是主因。

1. **每次搜尋都先做一次沒人用的大統計。** Search 在查詢前後各統計一次全部來源資料，
   實測共 8 到 10 秒；案卷最多等 8 秒，所以怎麼問都會逾時。
2. **問錯問題。** 案卷拿內部代號去搜尋，例如
   `daily_learning_paper_momentum weight change`。沒有任何新聞會寫這種字。
3. **索引裡大多是沒人查的資料。** 約 83% 是行情列，案卷從來不查。
   另外同一個論壇頁面每抓一次就多一列，有一頁存了 971 列，會把結果洗版。
4. **資料其實有。** 近 14 天標題提到台積電的新聞有 85 則、鴻海 21 則、0050 37 則
   （不重複標題）。用真問題、去掉重複後模擬，大多拿到相關內容。

順序：先拿掉那個統計並問對問題，再清索引，再刪沒人用的程式，最後才收斂授權和開嚴格驗證。
每一步上線並在 hosted 驗證後，才開下一步。

原本提的「案卷改由一個服務組」撤回：已核准的設計寫的是共用程式庫、不新增服務，
現在的程式也照這樣做。

## 1. What the accepted designs already say

| Source | Rule | State today |
|---|---|---|
| `SD_MEMORY_KNOWLEDGE_INTEGRATION_2026-11-13.md` M3 | One case-file composer, a library used by owner services, no new service | Followed: `services/knowledge/case_file.py`, five call sites in three services |
| same, M4 | The daily cycle builds its query from the pool-health shortfall, member families and underlyings; no fixed query | Not followed: the shortfall is computed but not passed on, and "families" holds strategy ids |
| same, M8 | Retrieval without governance authorisation fails closed | Not followed on dev: Search runs permissive |
| same, M9 | Quality is measured on a real evaluation set, with p95 latency | Not done; the recorded queries are unusable for it (section 2.1) |
| `docs/03/SD-03_source_knowledge_evidence.md` | `LicenseEntitlementPolicy` holds provider, persona and workspace usage constraints | Never built; grants are claims in two tokens |

This document adds no new architecture. It returns the chain to these rules.

## 2. Measured facts

Evidence: `~/claude-evidence/inventory/case-file-search-20261210/` on the
development host.

### 2.1 The question is an internal identifier

`retrieval_query_log` holds 80 queries from 2026-11-17 to 2026-12-08, all from
case files, with 21 distinct texts. Every text is made of internal names; a few
also carry a bare ticker.

| Text | Times |
|---|---|
| `daily_learning_paper_momentum weight change` | 41 |
| `strategy-persona-039ad01f8bcd2b4aa466 2317 consult` | 5 |
| `MT-2 consult` | 2 |

Two consequences:

- The keyword half of hybrid search requires every token to match. The three
  texts tested (the daily one, a 2317 consult and the 2026-12-09 meeting) match
  0 research rows. `鴻海` alone matches 2,495 and `台積電` 6,620.
- The vector half still returns its nearest rows, whatever they are. Results on
  2026-12-08 included papers on AlphaFold2 and "Foundational Learning". One
  0050 news item looked relevant.

Causes in code: `persona_cycle_controller._subject_inputs` puts
`artifact["strategy_id"]` in `families`; `meeting_triggers.py` builds the topic
as `Pool evolution review for <persona id> (<week>)`; `evidence_query()` joins
those strings.

### 2.2 Most of the index has no reader

| Source type | Active rows | Requested by case files |
|---|---|---|
| market | 58,480 | no |
| news | 6,893 | yes |
| social | 3,536 | yes |
| paper | 663 | yes |
| macro | 534 | yes |
| internal_note | 3 | yes |

Market rows are 83% of the index. 15,471 of them were updated in the last seven
days, each with an embedding. No code outside `services/search` reads the index
table, and case files take market data from the facts group.

There are also repeats. A forum board page is indexed again each time it is
collected, and earlier snapshots stay active. `cmoney.tw/forum/stock/2330` has 971
active rows, all with the same `source_dedupe_key`.

| Source type | Active rows | Distinct `source_dedupe_key` |
|---|---|---|
| news | 6,895 | 5,681 |
| social | 3,536 | 1,692 |
| paper | 663 | 164 |

Macro rows (849 rows, 3 keys) are a time series behind one address, so that key
must not be used to collapse them.

### 2.3 Every query pays for two whole-table summaries

Before each query Search computes the newest time per source type over all
source records. After it, Search summarises all knowledge objects. Both only fill
a diagnostic field in the response, and no reader of that field was found outside
the Search tests.

| Summary | Rows | Measured |
|---|---|---|
| source records | 88,517 | 6,962 ms and 5,501 ms |
| knowledge objects | 98,762 | 2,487 ms and 2,999 ms |

The result is cached for 30 seconds, but case-file queries are minutes apart. The
sum exceeds the 8 s client limit whatever the question is. The query log does not
include this time, which is why it showed 859 ms on 2026-12-07 for a case file that
timed out.

The first search also uses up the 5 s budget for checking results. On 2026-12-10
three queries logged 5.1, 9.3 and 6.3 s and served 2, 1 and 1 rows of 8. Replaying
the access check on the first 40 candidates accepted all of them, so rows were
dropped for lack of time, not by policy.

The time limits are in the wrong order as well. The database stops at 10 s and the
case-file client at 8 s, so the database keeps working for a caller that has gone.

### 2.4 A wrong question is also expensive

The production SQL, run read-only with the real vectors of the old questions and
of candidate new ones. Pages read do not depend on what is cached; times do, so
they are not compared here.

| Question | Pages read | First results |
|---|---|---|
| 2026-12-10 meeting topic (as sent) | 60,467 | events with codes and no text |
| 2026-12-09 meeting topic (as sent) | 60,153 | the same, and unrelated papers |
| `daily_learning_paper_momentum weight change` | 5,905 | mostly unrelated papers |
| `鴻海 2317` | 4,386 | mostly Hon Hai news |
| a sentence about 2317 | 2,474 | six of eight are the repeated forum page |
| a sentence about 2330 | 2,131 | all eight are the repeated forum page |
| a sentence about 0050 | 2,581 | mostly 0050 news and posts |

pgvector applies filters after an approximate index scan. The meeting topics land
among market rows and discard about 19,800 of them.

A simulation with one row per page, any-term keywords and a real sentence returned
mostly relevant items for 2317, 2330 and 0050, and the 1993 paper on buying
winners and selling losers for the momentum mechanism. So the question alone is
not enough: the repeats must go too.

### 2.5 Authorization is in the wrong place

- The issuer holds one constant grant and copies it into two tokens
  (`PERSONA_SEARCH_SERVICE_TOKEN`, `RESEARCH_CASE_FILE_SEARCH_READ_TOKEN`).
  Changing who may read what means issuing tokens again.
- The case-file client decodes its token and repeats the claims in the request
  body.
- Dev Search is permissive: a caller without a token is believed when it
  declares its own grants. Staging and production compose files define no
  `search-svc` today.

### 2.6 Code without a live caller

Found by searching non-test callers. Each item is checked again before removal.

| Item | Finding |
|---|---|
| `services/memory/search_retrieval.py` `SearchServiceClient` | Sends a field Search rejects. Its one caller, `negative_memory.py`, omits a required argument and hides the error with `except Exception: pass` |
| `/api/search/v2/alpha-query` and `structured_alpha.py` (500 lines) | The route has no caller. The module is also wired into the gateway as a retrieval mode that no caller requests, so both go together |
| `/api/search/query/request-documents-compat` | no caller |
| `/api/search/query` (v1) | smoke scripts and the dead memory client only |
| `qdrant_backend.py` (261 lines) | no importer; kept by the older design as an evaluation baseline |

### 2.7 Corrections to earlier statements

The coordinator told the operator the following on 2026-12-09. They were wrong.

| Said | Correct |
|---|---|
| The grant is copied across 63 identities | The issuer makes 68 tokens; the grant is in two |
| BFF and memory get around the authorization | BFF calls only index operations; the memory client is dead code. The open door is real, but the only live composer path without a Search credential is the evolution executor |
| One service should compose case files | This contradicts M3 and is withdrawn |

### 2.8 Index backlog (2026-12-11)

Read-only on hosted dev at about 10:35Z. The backlog is the count of indexable
knowledge objects above the phase A cursor, so new captures wait behind it in
append order.

| Type | Objects waiting |
|---|---|
| market | 17,850 |
| news | 2,366 |
| social | 681 |
| paper | 91 |

Each 300 s scheduler tick indexed 4 objects (batch 16, chunk 4, 15 s budget),
about 1,150 a day. About 3,700 market, 500 to 640 news and 100 social objects
arrive per day, so the backlog grew from 16,291 (2026-12-09) to 21,065. The
newest indexed news event was 2026-12-06T23:15Z and no news was indexed in the
last 24 hours. The 88 real queries logged since 2026-11-17 returned no market row.

## 3. Target: one path per responsibility

| Responsibility | Single owner | Removed |
|---|---|---|
| What to ask | The composer, from typed subject fields filled by the decision owner | Topic strings and strategy ids used as a query |
| What is searchable | The index pipeline: only types a reader requests | Market rows in the research index |
| Who may read what | One policy in Search, keyed by reader role and purpose | Grant claims in tokens, the echo in the request body |
| Who is calling | The token, identity only; always required | Permissive mode on dev |
| Composing the case file | The existing library | Nothing; no new service |

### 3.1 The question

The subject gains typed fields. The owner fills them from records it already
reads: company name and ticker, the strategy's hypothesis or mechanism, the pool
shortfall, and the agenda for a meeting. The composer builds two parts:

- **Terms**: names and tickers. The keyword half matches any of them.
- **Sentence**: the hypothesis or the shortfall in words, for the vector half.

Internal ids never enter either part. When neither part can be built, the
composer does not call Search and records `no_question` with the missing field.
That is an honest empty result, not an owner failure, so it must not make the
evolution executor refuse.

This is deterministic. LlamaIndex and LangChain offer the same split (structured
terms plus a semantic string) by asking a model to write it. Our owners already
hold the structured values, so a model call would add cost and errors for
nothing.

Settled on hosted on 2026-12-10:

- Two of the three trading personas have an empty pool. The persona record still
  names the instrument (`traits.instruments`, for example `0050.TWSE`), so it is the
  fallback when no member gives one.
- The registry entry of a member holds the symbol and the kind of logic
  (`close_to_close_momentum`). The composer already reads that entry before it
  searches, so the question is built in one place, not at five call sites.
- Names come from `l2_relevance_vocabulary.json` (50 names, including 2330 and
  2317). A code without a name, such as 0050, is used as it is. No new list.

### 3.2 The index

Stop indexing market rows and retire the existing ones. The pipeline already
skips one kind (`collector_market_bundle`) as "not semantic documents"; this
extends that rule to the source type.

Keep one active row per `source_dedupe_key` for news, social and paper: the newest
snapshot. The key is already stored on every row.

| Option | Effect | Choice |
|---|---|---|
| Stop indexing market rows | Smaller index, no embedding cost for them | Recommended |
| Partial vector index without market rows | Fixes the scan, keeps paying for embeddings nobody reads | Fallback if a reader is found |
| Raise scan limits or the timeout | Hides the cause | Rejected |

The source records stay in the source store; only derived search rows go. The
market-data owner (`cb4f6795`) confirms that nothing reads them first.

### 3.3 Authorization

Search gets the SD-03 policy as one checked-in table: reader role, purpose,
license scopes, entitlements, environment. It reuses the
`case_file_search_reader` role from #8638. The operator's decisions carry over
unchanged: dev only, persona-internal and research-demand case files granted,
external Agora participants blocked, evolution case files not granted.

OpenFGA's guidance for retrieval separates filtering before and after the
search. Our grants are few and coarse, so a table applied as a filter before
ranking is enough; a policy engine is not needed.

Strict mode follows once each live caller has an identity:
`search-index-scheduler`, the source-ingest completion notice, the BFF index
operations, the evolution executor (identity without the grant, so it gets an
empty result as today) and the smoke scripts.

## 4. Steps

One step at a time. The next opens after the previous one is served and its
check has passed on hosted dev. One exception, approved on 2026-12-10: 1c runs
alongside 1b, because 1b cannot pass its check for 2330 before 1c is served.

| Step | Change | Check on hosted dev |
|---|---|---|
| 1a | Search: no whole-table summary on the query path, limits in order, any-term keywords | A natural case-file query completes without a timeout, and the logged time matches the caller's wait |
| 1b | Composer: real question (3.1); relevance probe | No logged query contains an internal id. Every case file cites excerpts from different pages that name its company or mechanism, or records `no_question` |
| 1c | Index: one row per page (3.2) | No page has more than one active news, social or paper row |
| 2 | Index: market rows (3.2) | No active market rows; natural case-file queries finish without a timeout for five trading days; p95 published |
| 3 | Remove the code in 2.6 | Services healthy, smoke passes, net deletion |
| 4 | One policy in Search (3.3), remove token claims and the echo | The same readers get the same rows; a reader outside the table gets none |
| 5 | Strict mode on dev | A request without a token is refused; scheduler, source-ingest, BFF and evolution still work |

Step 1 is first because better authorization cannot make a wrong question useful.
1b cannot pass its check for 2330 before 1c is served. Step 3 comes before 4 and 5
so that dead callers need no identity.

Two existing items change with step 1:

- `probe:case-file-research-evidence` passes on any non-test excerpt, so an
  irrelevant paper would turn it green. It takes the 1b check instead.
- `RETRIEVAL-MODEL-EVAL-REAL-QUERIES-20261113` waits for 150 real queries. The
  80 recorded so far must not count; counting starts when step 1 is served.

## 5. Runtime budget

No new writer, job or store. Step 2 ends about 2,200 market row updates with
embeddings per day (15,471 in seven days) and retires 58,480 rows. The table is
2.7 GB with a 538 MB vector index, on a database limited to 1 GiB of memory. The
space recovered is measured in step 2, not assumed here.

## 6. Decisions for the operator

1. Step 1: approved on 2026-12-10 (1a and 1b).
2. Retire the older snapshots of the same page from the search index (1c). Source
   records stay. Approved on 2026-12-10 and opened as
   `SEARCH-INDEX-ONE-ROW-PER-PAGE-20261210`. Correction to 2.2: the cmoney forum
   and Instagram popular rows are distinct posts, not re-captures. The collector
   gives each post its own URL fragment (`#article-<id>`, `#reel-<code>`), but
   `normalize_url` drops the fragment, so every post gets the board key and the
   first post's source owner. The operator chose on 2026-12-11 not to hold 1c,
   so those posts are out of search until the
   source-ingest key fix and a re-key of the old rows land (market data owner);
   1c has no per-connector case and re-activates a row whose key changes.
3. Take market rows out of the research search index (step 2). Approved on
   2026-12-11 after the backlog measurement in 2.8; opened as
   `SEARCH-INDEX-NO-MARKET-ROWS-20261211`.
4. Delete the code in 2.6 after the second check (step 3).

## 7. Not covered

- The 2026-12-09 daily cycles of all three personas failed with
  `agent_ensure_unavailable:http_503` before composing a case file. On 2026-12-10
  two of three composed one and then failed at the tool broker. The persona-loop
  owner has both.
- 952 of 6,893 news rows are GDELT events with codes and no text. Whether to
  collect them is a source decision.

## 8. References

- pgvector 0.8.0, Filtering and Iterative Index Scans:
  https://github.com/pgvector/pgvector/blob/v0.8.0/README.md
- OpenFGA, RAG authorization:
  https://openfga.dev/docs/modeling/agents/rag-authorization
- LlamaIndex, auto-retrieval:
  https://developers.llamaindex.ai/python/examples/vector_stores/elasticsearch_auto_retriever
- Elastic and LangChain, self-querying retrievers:
  https://www.elastic.co/search-labs/blog/self-querying-retrievers
