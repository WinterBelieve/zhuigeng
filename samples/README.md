# 範例資料夾（read、facts、script、check 開發用）

三個範例分別是獎學金、修課、畢業三種公告，都是 115 年 10–11 月的真實公告。
用法照 AGENTS.md 第 4 節：**先複製到 `jobs/`，再對 `jobs/` 執行，不要直接改這裡。**

```
xcopy /E /I samples\job_demo jobs\demo
python -m stages.facts jobs\demo --style formal
```

| 資料夾 | 公告 | 這則公告會考到什麼 |
|---|---|---|
| `job_demo` | 清寒優秀學生勵學獎學金（獎學金） | 內文＋3 頁 PDF；金額在附件被拆到第 1、2 頁；內文寫「114學年度」、附件寫「前學年度」 |
| `job_course` | 115-1 申請課程停修（修課） | 兩個附件（英文 3 頁、中文 1 頁），重點在中文附件；中文寫第 9～14 週、英文寫第 9～12 週，原文自己不一致；原文沒寫金額 |
| `job_graduation` | 115-1 大學部畢業生離校及領證書（畢業） | 內文是空的，重點全在 PDF；有好幾個不同日期；附件裡有承辦窗口的分機、信箱，要列成「聯絡窗口」 |

每個資料夾裡：

| 檔 | 誰產生 | 說明 |
|---|---|---|
| `request.json` | 擴充功能 | 面板送出的請求 |
| `document.json` | read | 內文記第 0 頁；每個附件各自從第 1 頁算。頁面文字是用 pypdf 5.1.0 抽的 |
| `facts.json` | facts | 預期的正確結果（全部 verified=true）。`job_demo` 故意少放一項資格（114學年度學雜費減免那句），核對時應該列為「未放進影片」 |
| `answers.json` | 隊長 | 只含這一則的答案表，完整的在 `data/answers.json`（人看的版本是 `data/answers.md`） |
| `formal/`、`meme/script.json` | script | 固定句型版跑出來的結果 |
| `job_demo/formal/transcript.json` | transcribe | 手寫的文字稿，**截止日故意念成十二月十二日**（原文十一日），check 要把 F1 的 `in_speech` 標成沒念對 |

## 給 read、facts、check 的注意事項（實際抓公告時發現的）

1. **比對前一定要先做 NFKC，再去掉所有空白。** 公告裡有外觀一樣、編碼不同的字：夢想啟航那則的「利」「年」、停修內文的「老」、離校 PDF 的「離、領、理、度、列、說」都是相容字（U+F900–FAFF）。不做 NFKC，「這串字有沒有出現在那一頁」會誤判成找不到。
2. **網頁內文有不換行空白（U+00A0）**，Python 的 `re.sub(r"\s+", "", s)` 會去掉，`str.replace(" ", "")` 不會。
3. **pypdf 抽出來的字會在句子中間換行**（例如「身心障\n礙學生」），比對前去掉換行就好。
4. **頁碼**：內文是 0；附件第幾頁是「那個附件」的第幾頁，`source` 寫附件檔名。有兩個附件時，兩個都會有第 1 頁。
5. **聯絡窗口要保留**（AGENTS.md 第 3 節，隊長當天決定）：公告上公開的承辦單位、承辦人、分機、信箱、總機照原文留著，列成 type 為 other、label 為「聯絡窗口」的重點，面板和影片結尾都會顯示，但不念進台詞。停修是 PDF 最後一行，離校是 PDF 的「經辦聯繫資訊」那段。
6. **`document.json` 多了 `url`、`title` 兩欄**（草稿原本沒有），script 段用 `title` 做開場說明，read 段請一起輸出。
7. **`missing`**：獎學金那則四欄都有；停修和離校原文都沒寫金額，`missing` 要有 `amount`。
8. 答案表是 AI 先整理、程式確認過字串在那一頁，但**還沒經過隊長人工核對**（`reviewed=false`）。

## 用答案表測 facts 的方法

`answers.json` 每一項有 `text`、`source`、`page`，和 `facts.json` 同樣的寫法；`also_in` 表示同一句也出現在別的位置，找到哪一個都算對。
`other` 是不屬於四大欄、但值得核對的句子，例如畢業那則的領證書梯次。
