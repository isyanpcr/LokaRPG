# Blind EN->ID RPG Localization Evaluation Pack

Paste this entire document into an external LLM judge (e.g., Gemini Web) to score
anonymous EN->ID game localization outputs without knowing which system produced each.

## Instructions for the Judge

Evaluate all **30** items below strictly and independently.
System labels (`System A`, `System B`, `System C`) are **shuffled per item** — do NOT
assume `System A` is the same tool across different items.

Score each listed system per item from **1 to 10** (integers) on three criteria:
1. **Naturalness (`1-10`)**: Sounds like real spoken Indonesian / natural RPG prose
   (clitics `-ku`/`-mu`, particles `kok`/`sih`, no textbook calques like `gawai`/`surel`).
2. **Accuracy (`1-10`)**: Preserves exact EN meaning, speaker intent, and numbers.
3. **Tone & Technical (`1-10`)**: Fits RPG bucket/register (`DIALOGUE`, `CHOICE`, `UI_MENU`),
   keeps MV codes intact (`\N[1]`, `\C[2]`, `\n<Name>`), and matches end punctuation/emojis.

### Required Output Format

1. First output a single strict `json` code block matching this schema:
```json
{
  "items": [
    {
      "id": "bm_001",
      "scores": {
        "System A": {"naturalness": 9, "accuracy": 9, "tone_register": 9}
      },
      "winner": "System A",
      "note": "Brief 1-sentence reason"
    }
  ]
}
```
2. Then provide a brief Markdown summary noting recurring translationese or escape defects.

---

## Evaluation Items

### [01/30] `bm_001` | Category: `escape_codes` | Bucket: `DIALOGUE` | Speaker: `Raka`

**Source (`EN`)**:
```text
\n<Raka>Halt, \N[1]! Are you carrying the \C[2]Red Potion\C[0] that \N[2] asked for?
```

**System A**:
```text
\n<Raka>Halt, ! Are \N[1]you carrying the Red Potion tha\C[2]t  asked f\C[0]or?\N[2]
```

**System B**:
```text
\n<Raka>Berhenti, \N[1]! Apakah Anda membawa \C[2]Ramuan Merah\C[0] yang diminta \N[2]?
```

**System C**:
```text
\n<Raka>Berhenti, \N[1]! Apakah kamu membawa \C[2]Red Potion\C[0] itu \N[2] diminta?
```

### [02/30] `bm_002` | Category: `escape_codes` | Bucket: `DIALOGUE` | Speaker: `NARRATOR`

**Source (`EN`)**:
```text
You received \I[64]\C[3]Silver Key\C[0]! Check your \C[1]bag\C[0] right now.
```

**System A**:
```text
You received Silver K\C\I[64][3]ey! Check your\C[0] bag right now.\C[1]\C[0]
```

**System B**:
```text
Kamu menerima \I[64] \C[3]Kunci Perak\C[0]! Periksa \C[1]tas\C[0] kamu sekarang.
```

**System C**:
```text
Anda menerima \I[64]\C[3]Kunci Perak\C[0]! Periksa \C[1]tas\C[0] Anda sekarang.
```

### [03/30] `bm_004` | Category: `escape_codes` | Bucket: `DIALOGUE` | Speaker: `Lyra`

**Source (`EN`)**:
```text
\nc<Lyra>Wait\|\., don't tell me \N[1] entered the tower alone!
```

**System A**:
```text
\nc<Lyra>Wait, don't tel\\|.l me  entered the tower alone!\N[1]
```

**System B**:
```text
\nc<Lyra>Tunggu\|\., jangan bilang \N[1] memasuki menara sendirian!
```

**System C**:
```text
\nc<Lyra>Tunggu\|\., jangan beri tahu aku \N[1] memasuki menara sendirian!
```

### [04/30] `bm_005` | Category: `escape_codes` | Bucket: `DIALOGUE` | Speaker: `Kael`

**Source (`EN`)**:
```text
Your current reward is \V[12] \G, courtesy of Captain \N[3].
```

**System A**:
```text
Hadiahmu saat ini adalah \V[12] \G, milik Kapten \N[3].
```

**System B**:
```text
Your current reward is  , c\V[12]\Gourtesy of Captain .\N[3]
```

**System C**:
```text
Hadiahmu saat ini adalah \V[12] \G, milik Kapten \N[3].
```

### [05/30] `bm_006` | Category: `escape_codes` | Bucket: `DIALOGUE` | Speaker: `Alden`

**Source (`EN`)**:
```text
Step \>quietly\< past the \C[4]sleeping dragon\C[0] near the altar.
```

**System A**:
```text
Melangkah \>dengan tenang\< melewati \C[4]naga tidur\C[0] di dekat altar.
```

**System B**:
```text
Melangkah \> dengan tenang\< melewati \C[4]naga yang tertidur\C[0] di dekat altar.
```

**System C**:
```text
Step qui\>etly past th\<e sleeping dra\C[4]gon near the altar.\C[0]
```

### [06/30] `bm_015` | Category: `mpp_choice_ex` | Bucket: `CHOICE` | Speaker: `NARRATOR`

**Source (`EN`)**:
```text
if(s[1]) Accept the secret mission
```

**System A**:
```text
if(s[1]) Terima misi rahasia
```

**System B**:
```text
if(s[1]) Terima misi rahasia
```

### [07/30] `bm_018` | Category: `mpp_choice_ex` | Bucket: `CHOICE` | Speaker: `NARRATOR`

**Source (`EN`)**:
```text
en(s[5]) Unlock the hidden basement
```

**System A**:
```text
en(s[5]) Buka kunci ruang bawah tanah yang tersembunyi
```

**System B**:
```text
en(s[5]) Buka kunci ruang bawah tanah yang tersembunyi
```

### [08/30] `bm_022` | Category: `mpp_choice_ex` | Bucket: `CHOICE` | Speaker: `NARRATOR`

**Source (`EN`)**:
```text
en(s[9]) Pretend you saw nothing
```

**System A**:
```text
en(s[9]) Anggaplah Anda tidak melihat apa pun
```

**System B**:
```text
en(s[9]) Berpura-puralah kamu tidak melihat apa pun
```

### [09/30] `bm_023` | Category: `layout_long_wrapping` | Bucket: `DIALOGUE` | Speaker: `Alden`

**Source (`EN`)**:
```text
Listen closely, because the northern pass will freeze over before dawn if we stay in this valley much longer without lighting the signal fires along the ridge.
```

**System A**:
```text
Dengarkan baik-baik, karena jalur utara akan membeku sebelum fajar jika kita tinggal di lembah ini lebih lama tanpa menyalakan api sinyal di sepanjang punggung bukit.
```

**System B**:
```text
Dengarkan baik-baik, karena jalur utara akan membeku sebelum fajar jika kita tinggal di lembah ini lebih lama tanpa menyalakan api sinyal di sepanjang punggung bukit.
```

### [10/30] `bm_027` | Category: `layout_long_wrapping` | Bucket: `DIALOGUE` | Speaker: `Kael`

**Source (`EN`)**:
```text
The council debated for seven straight hours in the marble hall, yet not a single elder dared to volunteer their own guard company for the expedition beyond the mist.
```

**System A**:
```text
Dewan berdebat selama tujuh jam berturut-turut di aula marmer, namun tidak ada satupun tetua yang berani mengajukan pasukan penjaga mereka sendiri untuk ekspedisi melewati kabut.
```

**System B**:
```text
Dewan berdebat selama tujuh jam berturut-turut di aula marmer, namun tidak ada satupun tetua yang berani mengajukan pasukan penjaga mereka sendiri untuk ekspedisi melewati kabut.
```

### [11/30] `bm_031` | Category: `layout_long_wrapping` | Bucket: `DIALOGUE` | Speaker: `Aldric`

**Source (`EN`)**:
```text
We searched every dusty archive shelf from dawn until dusk, checked the cipher index three times over, and finally uncovered the hidden ledger tucked behind the royal portrait.
```

**System A**:
```text
Kami mencari di setiap rak arsip yang berdebu dari fajar hingga senja, memeriksa indeks sandi sebanyak tiga kali, dan akhirnya menemukan buku besar tersembunyi yang terselip di balik potret kerajaan.
```

**System B**:
```text
Kami mencari di setiap rak arsip yang berdebu dari fajar hingga senja, memeriksa indeks sandi sebanyak tiga kali, dan akhirnya menemukan buku besar tersembunyi yang terselip di balik potret kerajaan.
```

### [12/30] `bm_036` | Category: `layout_long_wrapping` | Bucket: `DIALOGUE` | Speaker: `NARRATOR`

**Source (`EN`)**:
```text
Please forgive my rough handwriting in this travel journal, because the wagon kept bouncing over rocky mountain trails the whole way back from the border outpost.
```

**System A**:
```text
Mohon maafkan tulisan tanganku yang kasar di jurnal perjalanan ini, karena kereta terus memantul di jalur pegunungan berbatu sepanjang perjalanan pulang dari pos perbatasan.
```

**System B**:
```text
Mohon maafkan tulisan tangan saya yang kasar di jurnal perjalanan ini, karena kereta terus memantul di jalur pegunungan berbatu sepanjang perjalanan pulang dari pos perbatasan.
```

### [13/30] `bm_037` | Category: `indonesian_possessives_casual` | Bucket: `DIALOGUE` | Speaker: `Lina`

**Source (`EN`)**:
```text
I must finish my study first, so that I can guide Alden tomorrow!
```

**System A**:
```text
Aku harus menyelesaikan studiku dulu, agar aku bisa membimbing Alden besok!
```

**System B**:
```text
Aku harus menyelesaikan studiku dulu, agar aku bisa membimbing Alden besok!
```

### [14/30] `bm_039` | Category: `indonesian_possessives_casual` | Bucket: `DIALOGUE` | Speaker: `Rina`

**Source (`EN`)**:
```text
Don't forget your promise before leaving my room.
```

**System A**:
```text
Jangan lupakan janjimu sebelum meninggalkan kamarku.
```

**System B**:
```text
Jangan lupakan janjimu sebelum meninggalkan kamarku.
```

### [15/30] `bm_042` | Category: `indonesian_possessives_casual` | Bucket: `DIALOGUE` | Speaker: `Raka`

**Source (`EN`)**:
```text
Check your sword and wash your hands before dinner.
```

**System A**:
```text
Periksa pedangmu dan cuci tanganmu sebelum makan malam.
```

**System B**:
```text
Periksa pedangmu dan cuci tanganmu sebelum makan malam.
```

### [16/30] `bm_044` | Category: `indonesian_possessives_casual` | Bucket: `DIALOGUE` | Speaker: `Kael`

**Source (`EN`)**:
```text
That mistake was my fault, not your mistake.
```

**System A**:
```text
Kesalahan itu salahku, bukan kesalahanmu.
```

**System B**:
```text
Kesalahan itu salahku, bukan kesalahanmu.
```

### [17/30] `bm_047` | Category: `indonesian_possessives_casual` | Bucket: `DIALOGUE` | Speaker: `Aldric`

**Source (`EN`)**:
```text
I brought your letter back to my village safely.
```

**System A**:
```text
Aku membawa suratmu kembali ke desaku dengan selamat.
```

**System B**:
```text
Saya membawa surat Anda kembali ke desa saya dengan selamat.
```

### [18/30] `bm_050` | Category: `indonesian_possessives_casual` | Bucket: `DIALOGUE` | Speaker: `Raka`

**Source (`EN`)**:
```text
Hey, stay out of my story and mind your own business!
```

**System A**:
```text
Hei, jangan ikut campur ceritaku dan urus urusanmu sendiri!
```

**System B**:
```text
Hei, jangan ikut campur ceritaku dan urus urusanmu sendiri!
```

### [19/30] `bm_051` | Category: `loanword_tech_traps` | Bucket: `DIALOGUE` | Speaker: `Lyra`

**Source (`EN`)**:
```text
Take a quick selfie with your smartphone before sending that email!
```

**System A**:
```text
Ambil selfie cepat dengan HPmu sebelum mengirim email itu!
```

**System B**:
```text
Ambil selfie cepat dengan ponsel cerdas Anda sebelum mengirim email itu!
```

### [20/30] `bm_053` | Category: `loanword_tech_traps` | Bucket: `DIALOGUE` | Speaker: `Rina`

**Source (`EN`)**:
```text
Click the blue link with your mouse and type the passcode on the keyboard.
```

**System A**:
```text
Klik tautan biru dengan mouse Anda dan ketikkan kode sandi pada keyboard.
```

**System B**:
```text
Klik tautan biru dengan mouse kamu dan ketikkan kode sandi pada keyboard.
```

### [21/30] `bm_055` | Category: `loanword_tech_traps` | Bucket: `DIALOGUE` | Speaker: `Lyra`

**Source (`EN`)**:
```text
Wait, oh my God, I forgot to mute my phone during briefing!
```

**System A**:
```text
Tunggu, ya Tuhan, aku lupa mematikan suara ponselku saat pengarahan!
```

**System B**:
```text
Tunggu, ya Tuhan, saya lupa mematikan suara ponsel saya saat pengarahan!
```

### [22/30] `bm_057` | Category: `loanword_tech_traps` | Bucket: `DIALOGUE` | Speaker: `Kael`

**Source (`EN`)**:
```text
Every detective in town still hums that cheesy 80s synth track.
```

**System A**:
```text
Setiap detektif di kota masih menyenandungkan lagu synth tahun 80an yang murahan itu.
```

**System B**:
```text
Setiap detektif di kota masih menyenandungkan lagu synth tahun 80-an yang murahan itu.
```

### [23/30] `bm_060` | Category: `loanword_tech_traps` | Bucket: `DIALOGUE` | Speaker: `Aldric`

**Source (`EN`)**:
```text
That old 90s keyboard still clicks louder than any modern smartphone.
```

**System A**:
```text
Keyboard lama tahun 90an itu masih berbunyi klik lebih keras dibandingkan smartphone modern mana pun.
```

**System B**:
```text
Keyboard lama tahun 90an itu masih berbunyi klik lebih keras dibandingkan smartphone modern mana pun.
```

### [24/30] `bm_061` | Category: `punctuation_emoji_parity` | Bucket: `DIALOGUE` | Speaker: `Lyra`

**Source (`EN`)**:
```text
Wait... did that statue just blink at me?
```

**System A**:
```text
Tunggu... apakah patung itu hanya berkedip ke arahku?
```

**System B**:
```text
Tunggu...apakah patung itu hanya berkedip ke arahku?
```

### [25/30] `bm_064` | Category: `punctuation_emoji_parity` | Bucket: `DIALOGUE` | Speaker: `Alden`

**Source (`EN`)**:
```text
Meet at 10:30 sharp with 300 HP.
```

**System A**:
```text
Bertemu tepat pukul 10:30 dengan 300 HP.
```

**System B**:
```text
Bertemu tepat pukul 10:30 dengan 300 HP.
```

### [26/30] `bm_067` | Category: `punctuation_emoji_parity` | Bucket: `DIALOGUE` | Speaker: `Kael`

**Source (`EN`)**:
```text
Victory feast tonight! 🔥
```

**System A**:
```text
Pesta kemenangan malam ini! 🔥
```

**System B**:
```text
Pesta kemenangan malam ini! 🔥
```

### [27/30] `bm_070` | Category: `punctuation_emoji_parity` | Bucket: `DIALOGUE` | Speaker: `Lyra`

**Source (`EN`)**:
```text
Cute stray kitten found near the inn :3
```

**System A**:
```text
Anak kucing liar yang lucu ditemukan di dekat penginapan :3
```

**System B**:
```text
Anak kucing liar yang lucu ditemukan di dekat penginapan :3
```

### [28/30] `bm_071` | Category: `rpg_short_ui` | Bucket: `UI_MENU` | Speaker: `SYSTEM`

**Source (`EN`)**:
```text
New Game
```

**System A**:
```text
Permainan Baru
```

**System B**:
```text
Permainan Baru
```

### [29/30] `bm_075` | Category: `rpg_short_ui` | Bucket: `UI_MENU` | Speaker: `SYSTEM`

**Source (`EN`)**:
```text
Guard
```

**System A**:
```text
Bertahan
```

**System B**:
```text
Penjaga
```

### [30/30] `bm_080` | Category: `rpg_short_ui` | Bucket: `CHOICE` | Speaker: `SYSTEM`

**Source (`EN`)**:
```text
Give up
```

**System A**:
```text
Menyerah
```

**System B**:
```text
Menyerah
```
