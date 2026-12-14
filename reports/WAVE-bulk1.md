# Wave report: bulk1 (2026-12-10)

Commit `52ea4dc` (PageLedger 0.9.1 with the table-pipe fix), `scripts/colab/ladder.yml`.
Shards `census-w1-01` to `-05` (`make_shards.py`: census scans on Drive with a cleared
licence, balanced by pages; `-05` is the three pilot volumes read again).

**Outcome: the OCR rungs ran; the image rung did not. The wave is stopped under campaign
rule 1 (sustained HTTP 401).** No text was staged or promoted.

| | |
|---|---|
| Volumes | 34 (3,759 pages) |
| OCR finished on Colab | 32 volumes |
| OCR failed | 2: `1920_trudy_tssu_t1_vyp_01.pdf`, `_vyp_02.pdf` are damaged on Drive (bytes after the first object header are noise; Poppler and pypdf cannot find a trailer). The harvest must fetch them again. |
| Image rung (Mini) | 29 volumes "completed" with **0 of 5,528 image requests answered**: every request got HTTP 401 from OmniRoute's `agy/` route. 3 more volumes were in the rung when it was stopped. |
| Colab VMs | 5 shards, 3 VMs at once, 12:37 to 00:03 UTC; 6.49 compute units (2,715.26 to 2,708.77) |
| OCR rate | median 2.7 pages/min per volume (Tesseract) and 2.8 (RapidOCR); 7 volumes at once per VM |
| Text selected (29 volumes, 2,849 pages) | Tesseract 1,465, text layer 936, RapidOCR 408, none 40 |
| Left for a person | 2,849 of 2,849 (2,764 `provider_failure`) |
| Most frequent holds | `suspicious_symbol_density` 3,011, `empty_text` 996, `capital_sign_in_word` 640, `fragmented_text` 395 |

## What happened

1. The `agy/` provider was refusing requests on OmniRoute for the whole wave: the first
   image request (12:58 UTC) and the last (20:26 UTC) both got 401. Cause, found on
   2026-12-11: Google had suspended the Antigravity account at about 02:00 UTC on
   2026-12-10 for using its login through a proxy, after 2,534 Antigravity calls on
   2026-12-09, many of them this lane's Gold dev and pilot image readings and the swarm's
   Hydrogen workers. Peter's appeal was granted that evening and he removed every
   Antigravity connection from OmniRoute. The `agy/` routes will not come back, so this
   wave cannot be rerun as configured; it needs another image reader.
2. PageLedger 0.9.1 treats an HTTP 401 like any other failed request: one retry, then the
   page is held as `provider_failure` and the job goes on and completes. So each job
   "completed" with no image reading, and `resume` will not read those pages again
   (needs item 15).
3. `image_rung.py`'s breaker counted 503, 402, 429 and no answer, not 401, so it never
   tripped, and it wrote `image.done` for each completed job. Fixed on the branch: 401
   and 403 trip the breaker, a job starts only after a canary answered 200, and a job
   whose image requests all failed is marked `image.halted`.
4. During a DNS outage on the Mini (16:30 to 16:51 UTC), three supervisors read the
   failed `colab sessions` call as "VM gone" and tried to start new VMs. Each attempt
   stopped at its first Drive check, so no second VM ran; `supervise.sh` now needs an
   answer from Colab before it calls a VM gone.

## Where things are

- The 34 jobs and their held-page views: `gdrive:Foundry-2026-12/bulk1-auth401/`. Their
  OCR readings are sound but cannot be given an image rung; the volumes will be read
  again in new jobs once the `agy/` route answers. The jobs of `7ea9ff1bb610` and
  `7c3bddf1846c` were being copied back from the Mini when the rung was stopped, so
  their Drive copies mix the Colab and Mini records.
- No scan, job copy or staged text from this wave is left on the Mini.
- To run the wave again: fix the route, then `PL_COMMIT=52ea4dc26564 bash
  scripts/colab/wave.sh bulk2 3 census-w1-01 ... census-w1-05` and
  `python3 scripts/colab/image_rung.py` (remove `pl-work/STOP_IMAGE_RUNG` first).
- Superseded: `scripts/colab/image_rung.py` was retired with OmniRoute in 1804f31 (OmniRoute was stopped 2026-12-13 23:15 EST (04:15Z 2026-12-14)), so the `image_rung.py` command above no longer works.
