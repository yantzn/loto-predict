# prediction strategy

## 現在の本採用strategy（Phase 1〜3 刷新版）

LINE通知でstrategyを明示しない場合、現在は LOTO6 / LOTO7 ともに次を使用します（環境変数 `PREDICTION_STRATEGY_LOTO6` / `PREDICTION_STRATEGY_LOTO7` で切替可能）。

- LOTO6: `disjoint_ev_v1`
- LOTO7: `disjoint_ev_v1`

### `disjoint_ev_v1` の設計思想

過去全履歴（LOTO6 1,328回・LOTO7 655回）の一様性検定および Out-of-Sample 検証で、過去100回の頻出（Hot）・EMA・ペア共起に統計的有意な次回予測力は認められませんでした。そこで本採用戦略は、独立試行において数学的に改善できる2つの軸へ特化しています。

1. **5口合算の当選確率（当選回率）の最大化 — 完全非重複 Disjoint カバレッジ**
   - LOTO6（5口×6個）: **30/43数字（69.8%）を重複ゼロ** でカバー。理論上限 13.58% に対し **13.34%** を達成。
   - LOTO7（5口×7個）: **35/37数字（94.6%）を重複ゼロ** でカバー。現行 `mixed_v2`（17.85%）に対し **18.90%**（相対 +5.9%）を達成。
2. **パリミュチュエル方式における期待配当（手取りROI）の最大化 — 非人気EV最適化**
   - 上限飽和しない連続スコアで 240 候補の非重複パーティションを比較し、最も山分けリスクが低い5口セットを選択。
   - 誕生日レンジ（1〜31のみ）の口をゼロにし、さらに誕生月・日重複ゾーン（1〜12）への集中を抑制。
   - 日本公式マークシートの10列グリッド（行・列・斜めライン）、3連番、等差数列、全偶奇、過去1等当選組合せとの完全一致、前回当選・公開Hot上位の単一口集中をペナルティ化。
   - 枠数が数字総数を超える口数（LOTO7 6口+ / LOTO6 8口+）でも、口間の最大ペア重複を最小化する Covering Design を自動適用。

### モード切替・比較ベースライン・動的口数配分

- `wheel_ev_v1`: 空振り回は増える代わりに、軸数字（2個）的中時の複数口同時当選（高分散）を狙うホイール戦略。
- `uniform_random`: バックテスト比較用の独立一様ランダム5口ベースライン。
- `disjoint_random`: 非人気補正なしの純粋な完全非重複5口ベースライン。
- **キャリーオーバー連動の動的口数配分（既定OFF）**: `DYNAMIC_SIZING_ENABLED=true` を設定すると、キャリーオーバー高騰回に口数を自動増額（例: LOTO6 は **7口＝42/43完全カバー・当選回率18.88%**）、CO 0円回は3口へ抑える予算再配分が動作します。
- 従来の `mixed_v3`（LOTO6）・`mixed_v2`（LOTO7）・`mixed_loto6` 等も明示指定で引き続き利用可能です。

### 運用信頼性・フィードバック・適応土台（Phase 1 & Phase 3）

- **キャッチアップ取得 & 多段スケジュール**: `fetch_loto_results` は最新回に加え直近35日の月別履歴を突き合わせて取りこぼし・キャリーオーバー額・等級別実配当を自動補完し、Cloud Scheduler（21:05 / 21:35 JST）で掲載遅延にも対応します。
- **重複通知の完全抑止**: `import_loto_results_to_bq` は新規挿入0件時に `notify` へ publish せず、`generate_prediction_and_notify` も `prediction_runs` で同一回号の既送信をチェックします。
- **実配当ベース自動照合 & 統計ドリフト監視**: 確定当選番号と実当選金（取得不可時は理論賞金）で過去予想を自動突合し、`prediction_evaluations`（`strategy`・`payout_source` 付き）へ保存してLINEへフィードバックします。また `drift_monitor.py` が直近履歴の一様性検定を行い、統計的有意な偏り（$p < 0.01$ または $|z| \ge 3.5$）発生時のみアラートを通知します。蓄積した実配当データは `payout_calibrator.py` で非人気重みのキャリブレーションに活用できます。

---

## 既存・比較用 strategy アーカイブ

`mixed_v2_tuned`はLOTO7専用の実験戦略です。本番`mixed_v2`の定数とseed系列は変更せず、lane3のpair依存を弱め、lane5で本数字品質を少し重く評価します。第675〜682回のholdoutでは2〜4等相当が32件で、本番`mixed_v2`の40件を下回ったため採用しません。

## mixed_loto6

`mixed_loto6` はロト6向けの5口strategyです。ロト7向けの `mixed_v3` をそのまま流用せず、ロト6の本数字6個・ボーナス1個の性質に合わせて、頻度、直近傾向、未出現間隔、組合せ補正、5口間の重複抑制を軽く組み合わせます。

profileは以下の5つです。

- `l6_hot_100_core`: 100回窓を主軸にした本線hot profile
- `l6_balanced_150`: 150回窓を使う安定枠
- `l6_recent_50`: 50回窓と直近30回を重視する短期傾向枠
- `l6_gap_repair`: 未出現間隔を補正し、0頻度数字を完全排除しない枠
- `l6_diverse_explore`: 他4口と重複しにくい探索枠

LINE通知のロト6予想は、明示strategyが指定されない場合 `mixed_v3` を使います。過去データ上の参考評価であり、当選保証ではありません。

## LOTO6 mixed_v3

`mixed_v3` はロト6でも利用できます。ロト6版は、単体頻度への収束を避けるために、Pair Affinity、20/50/100回のEMA風直近スコア、Hot/Neutral/Coldバランス、5口全体のcoverage penaltyを使います。

目的は「5口全体で同じ数字に寄りすぎないこと」です。第2000〜2109回の検証では、既存 `mixed` の平均ユニーク数字数が約15.95だったのに対し、ロト6 `mixed_v3` は約25.04まで増えました。

現在のロト6LINE通知デフォルトは `mixed_v3` です。Pair Affinityは0.30〜0.34の範囲から0.32、candidate attemptsは速度と探索のバランスから8、coverage penaltyは5口で20〜28個程度のユニーク数字を目標に調整しています。

## mixed_v3

`mixed_v3` は `mixed_v2` を壊さずに追加したロト7向け strategy です。
目的は当選保証ではなく、過去データ上の検証で profile ごとの役割を比較しやすくし、seed 固定ではなく profile/window の勝ち筋を評価できるようにすることです。

650-679 validation では、初期 `mixed_v3` は 3等相当3件、4等相当218件でした。3等相当は draw 674/679 に偏り、`lane1_ema_hot_core` が最も良く、`lane2_pair_weighted_core` と `lane4_bonus_aware_balanced` は上位一致に弱い傾向でした。

この結果を受けて、現在の `mixed_v3` は以下の方針に再調整しています。

- `lane1_ema_hot_core` は維持し、100回窓と50回探索を厚くする。
- `lane2_pair_weighted_core` は pair affinity をごく弱い補助に下げ、本数字頻度とEMAへ戻す。
- `lane3_long_200_balanced` は150回窓を主軸、200回窓を長期補助にする。
- `lane4_bonus_aware_balanced` は bonus affinity をさらに弱め、hit4狙いの本数字・組合せfit profileに寄せる。
- 5profileの候補をbeam searchで共同選択し、5口coverage 22〜25個を目標にする。
- 通常数字は原則2口まで、上位core数字だけ最大3口まで許容する。

## profiles

| index | profile | role |
| --- | --- | --- |
| 1 | `lane1_ema_hot_core` | 100回窓の本数字頻度とEMAを中心に、50回窓の探索も使う本線profile |
| 2 | `lane2_pair_weighted_core` | pair affinity は弱いtiebreakerに留め、frequency/EMAを主軸にするprofile |
| 3 | `lane3_long_200_balanced` | 150回窓を主軸、200回窓を長期補助として使うbalanced profile |
| 4 | `lane4_bonus_aware_balanced` | bonus affinityをかなり弱い補助に留め、hit4向けの自然な組合せを狙うprofile |
| 5 | `lane5_diversity_repair` | 50回窓の探索と軽いcoverage repairで他profileを補完するprofile |

## history window

- `100`: 主軸。650-679では avg_best_score が高く、lane1/lane2/lane3/lane4 の中心に置く。
- `50`: 探索枠。650-679では ticket単位の hit4+ / hit5+ が最も高く、lane1/lane5で残す。
- `150`: 補助。単独固定ではなく、medium windowとして参照する。
- `200`: 長期補助。650-679ではやや弱かったため、主軸ではなくsecondary/longとして扱う。

## score components

- `primary_frequency`: profile の主window内での本数字頻度。
- `secondary_frequency`: 補助window内での本数字頻度。
- `recent_frequency`: 直近寄りの頻度。
- `ema_recent`: 直近出現をなめらかに反映するEMA score。
- `pair_affinity`: 既に選んだ数字との共起傾向。現在は補助信号として弱めに使う。
- `bonus_affinity`: bonus数字としての傾向。現在は最大0.08程度の弱い補助。
- `coverage_gap`: 既存ticketで使われていない数字の補完。現在は探索枠でも強くしすぎない。
- `gap`: 最後に出てからの間隔。
- `trend`: recent と primary frequency の差分。
- `combination_fit`: 奇偶、合計値、連番、レンジ、ticket間重複の軽い補正。

## profile-specific exploration width

`mixed_v3` は profile ごとに top-k stochastic selection の探索幅を変えます。
`lane1_ema_hot_core` と `lane4_bonus_aware_balanced` は少し狭くして本線寄りにし、`lane5_diversity_repair` は広くして探索枠を維持します。

## seed policy

seed は再現性のために使いますが、特定seedを本番ロジックに固定しません。
JSONL の `seed_optimization_used` は `false` とし、profile / draw / history window の傾向を優先して評価します。

## adoption policy

`mixed_v3` は以下を満たす場合だけ本番予想候補にします。

- `mixed_v2` より 3等相当または4等相当が増える。
- `avg_best_score` が改善する。
- draw 674/679 など特定回だけに偏っていない。
- seed分散が大きく悪化していない。
- 650-679 validation だけでなく、675以降または680以降 holdout でも悪化しない。

第600〜682回、seed 1〜10の再調整後評価では、`mixed_v3`の平均coverageは24.95、同じ数字を4口以上で使うrunは0%まで改善しました。ただし4等以上は8件で、同seed帯の`mixed_v2`の16件を下回りました。このためLOTO7本採用は`mixed_v2`を維持し、`mixed_v3`は今後のholdoutで上位一致が改善した場合だけ採用候補へ戻します。
