# Lovec propadů – pokus (Ethereum a Solana, DEMO účet)

⚠️ Jen **virtuální peníze** na demo (paper) účtu Alpaca. Je to experiment.

**Jak funguje:** každou minutu kontroluje Ethereum a Solanu. Když cena za 15 minut spadne o 3 % a víc, koupí za 10 000 $ a čeká na odraz. Prodá při zisku +3 %, ztrátě −1,5 % nebo nejpozději po 60 minutách. Když za den prodělá víc než 1 000 $, do půlnoci už nenakupuje.

**Proč tahle metoda:** v testu 6 minutových strategií na datech 2025–2026 (`research/`, výsledky v `results/research.md`) byla jediná, která v roce 2026 vydělala i s poplatky Alpaky (0,25 % za nákup i prodej). V roce 2025 ale prodělala, proto je to pokus. Bitcoin nehlídá, ten na stejném účtu obchoduje hlavní bot.

Předchozí pokus (EMA křížení každou minutu) prodělal 272 $ ve 4 obchodech. V testu by za rok přišel o 99 % účtu kvůli poplatkům; jeho deník je v `results/journal_ema.csv`.

**Stav:** [STATUS.md](STATUS.md) (obnovuje se každou hodinu). Obchody živě: Alpaca → Paper účet → Orders.

**Zastavení:** Actions → Minutový bot → ⋯ → Disable workflow, a u běžícího běhu Cancel workflow.

## Cvičný sniper (BEZ PENĚZ)
Napodobuje „sniper“ bota z TikToku, který kupuje úplně nové memecoiny. Sleduje živě nové tokeny na Ethereu a Solaně, podle stejných pravidel „jakože“ koupí za 100 $ a zapisuje, co by se stalo. **Nic se nekupuje doopravdy.** Stav: [sniper/STATUS.md](sniper/STATUS.md).
