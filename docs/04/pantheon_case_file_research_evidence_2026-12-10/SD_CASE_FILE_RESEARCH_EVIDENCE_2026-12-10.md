# SD: research evidence in decision case files

Status: proposal. On 2026-12-10 the operator approved writing this document and
adding its class to the problem register. No implementation task is approved.
Author: Meeting Center coordinator (`e181450a`).
Code read on `origin/dev` `dced98806a`; hosted dev read on 2026-12-10, read-only.

## 0. 給操作者的摘要

案卷到現在還沒有引用過一則有用的研究資料。我們連續修了來源類型、授權、索引，
每一個都是真的缺陷，但都不是主因。

1. **問錯問題。** 案卷拿內部代號去搜尋，例如
   `daily_learning_paper_momentum weight change`。沒有任何新聞會寫這種字。
2. **索引裡大多是沒人查的資料。** 約 83% 是行情列，案卷從來不查行情列，
   但搜尋時要先掃過它們再丟掉，所以又慢又不相關。
3. **資料其實有。** 近 14 天標題提到台積電的新聞有 85 則、鴻海 21 則、0050 37 則
   （不重複標題）。

建議順序：先問對問題，再清索引，再刪沒人用的程式，最後才收斂授權和開嚴格驗證。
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

There are also repeats: one social post title appears 971 times and another 609
times, and 663 paper rows hold 164 distinct titles.

### 2.3 Slow and irrelevant probably share a cause

The production hybrid SQL, run read-only with the vectors of existing rows:

| Query vector taken from | First run | Second run | Rows scanned and discarded |
|---|---|---|---|
| a news row | 423 ms | 14 ms | none seen |
| a market row (official reference) | 8,027 ms | 289 ms | 19,882 |
| a market row (collector public web) | 2,853 ms | 320 ms | 19,893 |
| a market row (vendor research) | 1,502 ms | 32 ms | 2,598 |

pgvector applies filters after an approximate index scan. A query vector that
lands among market rows walks through thousands of them before it finds a row
it may return. The scan stops at 20,000 tuples by default.

This fits the 2026-12-09 meeting, which timed out although the index fix #8624
was served. It is an inference: that meeting's own vector was not measured.

The time limits are also in the wrong order. The database stops at 10 s and the
case-file client at 8 s, so the client gives up while the database still works.

### 2.4 Authorization is in the wrong place

- The issuer holds one constant grant and copies it into two tokens
  (`PERSONA_SEARCH_SERVICE_TOKEN`, `RESEARCH_CASE_FILE_SEARCH_READ_TOKEN`).
  Changing who may read what means issuing tokens again.
- The case-file client decodes its token and repeats the claims in the request
  body.
- Dev Search is permissive: a caller without a token is believed when it
  declares its own grants. Staging and production compose files define no
  `search-svc` today.

### 2.5 Code without a live caller

Found by searching non-test callers. Each item is checked again before removal.

| Item | Finding |
|---|---|
| `services/memory/search_retrieval.py` `SearchServiceClient` | Sends a field Search rejects. Its one caller, `negative_memory.py`, omits a required argument and hides the error with `except Exception: pass` |
| `/api/search/v2/alpha-query` and `structured_alpha.py` (500 lines) | The route has no caller. The module is also wired into the gateway as a retrieval mode that no caller requests, so both go together |
| `/api/search/query/request-documents-compat` | no caller |
| `/api/search/query` (v1) | smoke scripts and the dead memory client only |
| `qdrant_backend.py` (261 lines) | no importer; kept by the older design as an evaluation baseline |

### 2.6 Corrections to earlier statements

The coordinator told the operator the following on 2026-12-09. They were wrong.

| Said | Correct |
|---|---|
| The grant is copied across 63 identities | The issuer makes 68 tokens; the grant is in two |
| BFF and memory get around the authorization | BFF calls only index operations; the memory client is dead code. The open door is real, but the only live composer path without a Search credential is the evolution executor |
| One service should compose case files | This contradicts M3 and is withdrawn |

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

To settle on hosted before writing code:

- which current pool members have a hypothesis or mechanism on record;
- where names come from. `l2_relevance_vocabulary.json` already maps 50 names,
  including 2330 and 2317 but not 0050, and the official listing rows carry
  names. Use one of these; do not add a third list.

### 3.2 The index

Stop indexing market rows and retire the existing ones. The pipeline already
skips one kind (`collector_market_bundle`) as "not semantic documents"; this
extends that rule to the source type. Also collapse repeated content to one
active row.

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
check has passed on hosted dev.

| Step | Change | Check on hosted dev |
|---|---|---|
| 1 | Real question (3.1); database limit below the client limit; relevance probe | No logged query contains an internal id. Every case file either cites an excerpt that names its company or mechanism, or records `no_question` |
| 2 | Index scope and repeats (3.2) | No active market rows; natural case-file queries finish without a timeout for five trading days; p95 published |
| 3 | Remove the code in 2.5 | Services healthy, smoke passes, net deletion |
| 4 | One policy in Search (3.3), remove token claims and the echo | The same readers get the same rows; a reader outside the table gets none |
| 5 | Strict mode on dev | A request without a token is refused; scheduler, source-ingest, BFF and evolution still work |

Step 1 is first because better speed or authorization cannot make a wrong
question useful. Step 3 comes before 4 and 5 so that dead callers need no
identity.

Two existing items change with step 1:

- `probe:case-file-research-evidence` passes on any non-test excerpt, so an
  irrelevant paper would turn it green. It takes the step 1 check instead.
- `RETRIEVAL-MODEL-EVAL-REAL-QUERIES-20261113` waits for 150 real queries. The
  80 recorded so far must not count; counting starts when step 1 is served.

## 5. Runtime budget

No new writer, job or store. Step 2 ends about 2,200 market row updates with
embeddings per day (15,471 in seven days) and retires 58,480 rows. The table is
2.7 GB with a 538 MB vector index, on a database limited to 1 GiB of memory. The
space recovered is measured in step 2, not assumed here.

## 6. Decisions for the operator

1. Open step 1, and later steps in this order.
2. Take market rows out of the research search index (step 2).
3. Delete the code in 2.5 after the second check (step 3).

## 7. Not covered

- The 2026-12-09 daily cycles of all three personas failed with
  `agent_ensure_unavailable:http_503` before composing a case file. The
  persona-loop owner has that; step 1 cannot be checked on a daily cycle until
  cycles run.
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
