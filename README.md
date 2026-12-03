# Minutový bot – pokus (Ethereum, DEMO účet)

⚠️ Jen **virtuální peníze** na demo (paper) účtu Alpaca. Je to experiment: chceme vidět naostro, jak se chová rychlý bot, jaké známe z TikToku.

- Obchoduje **ETH/USD** a rozhoduje **každou minutu**. Hlavní bot (soukromý repozitář `trading-bot`) obchoduje Bitcoin, takže si nepřekáží.
- **Vstup:** EMA 9 min překříží EMA 21 min nahoru a RSI(7) < 70.
- **Výstup:** zisk +0,4 %, ztráta −0,3 %, nebo otočení EMA dolů.
- **Velikost:** 10 000 $ na obchod. **Denní limit ztráty:** 1 000 $.
- **Poplatek Alpaky:** 0,25 % za nákup i prodej. Proto potřebuje každý obchod vydělat víc než ~0,5 %, jinak skončí v mínusu.

**Stav:** [STATUS.md](STATUS.md) se obnovuje každou hodinu. Obchody živě uvidíš v Alpace (Paper účet → Orders).

**Zastavení:** Actions → Minutový bot → ⋯ → Disable workflow, a u běžícího běhu Cancel workflow.
