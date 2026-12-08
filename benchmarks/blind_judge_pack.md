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
\n<Raka>Berhenti, \N[1]! Apakah kamu membawa \C[2]Red Potion\C[0] itu \N[2] diminta?
```

**System B**:
```text
\n<Raka>Berhenti, \N[1]! Apakah Anda membawa \C[2]Ramuan Merah\C[0] yang diminta \N[2]?
```

**System C**:
```text
\n<Raka>Berhenti,\N[1]! Apakah kamu membawa\C[2]Ramuan Merah\C[0]yang diminta oleh\N[2]?
```

**System D**:
```text
\n<Raka>Halt, \N[1]! Are you carrying the
```

**System E**:
```text
\n<Raka>Berhenti, \N[1]! Apakah Anda membawa \C[2]Ramuan Merah\C[0] yang diminta \N[2]?
```

### [02/30] `bm_002` | Category: `escape_codes` | Bucket: `DIALOGUE` | Speaker: `NARRATOR`

**Source (`EN`)**:
```text
You received \I[64]\C[3]Silver Key\C[0]! Check your \C[1]bag\C[0] right now.
```

**System A**:
```text
Kamu menerima\I[64]\C[3]Kunci Perak\C[0]! Periksa\C[1]tas\C[0]milikmu sekarang.
```

**System B**:
```text
Anda menerima \I[64]\C[3]Kunci Perak\C[0]! Periksa \C[1]tas\C[0] Anda sekarang.
```

**System C**:
```text
Kamu menerima \I[64] \C[3]Kunci Perak\C[0]! Periksa \C[1]tas\C[0] kamu sekarang.
```

**System D**:
```text
You received \I[64]\C[3]Silver Key\C[0]!
```

**System E**:
```text
Anda menerima \I[64]\C[3]Kunci Perak\C[0]! Periksa \C[1]tas\C[0] Anda sekarang.
```

### [03/30] `bm_003` | Category: `escape_codes` | Bucket: `DIALOGUE` | Speaker: `Aldric`

**Source (`EN`)**:
```text
Hold on\., I still need \V[5] more shards before the gate opens\^
```

**System A**:
```text
Tunggu sebentar\., aku masih membutuhkan\V[5]potongan lagi sebelum gerbang terbuka\^
```

**System B**:
```text
Hold on\., I still need \V[5] more shards
```

**System C**:
```text
Tunggu\., saya masih membutuhkan \V[5] pecahan lagi sebelum gerbang terbuka\^
```

**System D**:
```text
Tunggu\., saya masih memerlukan \V[5] pecahan lagi sebelum gerbang terbuka\^
```

**System E**:
```text
Tunggu\., aku masih membutuhkannya \V[5] lebih banyak pecahan sebelum gerbang terbuka\^
```

### [04/30] `bm_004` | Category: `escape_codes` | Bucket: `DIALOGUE` | Speaker: `Lyra`

**Source (`EN`)**:
```text
\nc<Lyra>Wait\|\., don't tell me \N[1] entered the tower alone!
```

**System A**:
```text
\nc<Lyra>Tunggu\|\., jangan bilang \N[1] memasuki menara sendirian!
```

**System B**:
```text
\nc<Lyra>Tunggu\|\., jangan katakan padaku\N[1]mengambil jalan menara sendirian!
```

**System C**:
```text
\nc<Lyra>Wait\|\., don't tell me \N[1]
```

**System D**:
```text
\nc<Lyra>Tunggu\|\., jangan bilang \N[1] memasuki menara sendirian!
```

**System E**:
```text
\nc<Lyra>Tunggu\|\., jangan beri tahu aku \N[1] memasuki menara sendirian!
```

### [05/30] `bm_005` | Category: `escape_codes` | Bucket: `DIALOGUE` | Speaker: `Kael`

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
Hadiahmu saat ini adalah \V[12] \G, milik Kapten \N[3].
```

**System C**:
```text
Hadiahmu saat ini adalah \V[12] \G, milik Kapten \N[3].
```

**System D**:
```text
Hadiahmu saat ini adalah\V[12] \G, dari Kapten\N[3].
```

**System E**:
```text
Your current reward is \V[12] \G, courtesy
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

**System C**:
```text
jika(s[1]) Terima misi rahasia
```

**System D**:
```text
if(s[1]) Terima misi rahasia
```

### [07/30] `bm_016` | Category: `mpp_choice_ex` | Bucket: `CHOICE` | Speaker: `NARRATOR`

**Source (`EN`)**:
```text
if(s[2]) Ask about the missing knight
```

**System A**:
```text
if(s[2]) Tanyakan tentang ksatria yang hilang
```

**System B**:
```text
if(s[2]) Tanyakan tentang ksatria yang hilang
```

**System C**:
```text
if(s[2]) Tanyakan tentang ksatria yang hilang
```

**System D**:
```text
jika(s[2]) Tanyakan tentang ksatria yang hilang
```

### [08/30] `bm_017` | Category: `mpp_choice_ex` | Bucket: `CHOICE` | Speaker: `NARRATOR`

**Source (`EN`)**:
```text
if(v[4]>=10) Pay the toll with gold
```

**System A**:
```text
if(v[4]>=10) Bayar tol dengan emas
```

**System B**:
```text
if(v[4]>=10) Bayar tol dengan emas
```

**System C**:
```text
jika(v[4]>=10) Bayar tol dengan emas
```

**System D**:
```text
if(v[4]>=10) Bayar tol dengan emas
```

### [09/30] `bm_023` | Category: `layout_long_wrapping` | Bucket: `DIALOGUE` | Speaker: `Alden`

**Source (`EN`)**:
```text
Listen closely, because the northern pass will freeze over before dawn if we stay in this valley much longer without lighting the signal fires along the ridge.
```

**System A**:
```text
Listen closely, because the northern pass
```

**System B**:
```text
Dengarkan baik-baik, karena jalur utara akan membeku sebelum fajar jika kita tinggal di lembah ini lebih lama tanpa menyalakan api sinyal di sepanjang punggung bukit.
```

**System C**:
```text
Dengarkan baik-baik, karena jalur utara akan membeku sebelum fajar jika kita tinggal di lembah ini lebih lama tanpa menyalakan api sinyal di sepanjang punggung bukit.
```

**System D**:
```text
Dengarkan baik-baik, karena jalur utara akan membeku sebelum fajar jika kita tinggal di lembah ini lebih lama tanpa menyalakan api sinyal di sepanjang punggung bukit.
```

**System E**:
```text
Dengarkan baik-baik, karena jalur utara akan membeku sebelum fajar jika kita tetap berada di lembah ini terlalu lama tanpa menyalakan api sinyal di sepanjang punggungan.
```

### [10/30] `bm_024` | Category: `layout_long_wrapping` | Bucket: `DIALOGUE` | Speaker: `Lyra`

**Source (`EN`)**:
```text
Every merchant between Silverbrook and the harbor told the exact same rumor about strange lights rising out of the sunken bell tower whenever the tide pulls back.
```

**System A**:
```text
Every merchant between Silverbrook and the
```

**System B**:
```text
Setiap pedagang antara Silverbrook dan pelabuhan menceritakan rumor yang sama tentang cahaya aneh yang muncul dari menara lonceng yang tenggelam setiap kali air pasang surut.
```

**System C**:
```text
Setiap pedagang antara Silverbrook dan pelabuhan menceritakan rumor yang sama tentang cahaya aneh yang muncul dari menara lonceng yang tenggelam setiap kali air surut.
```

**System D**:
```text
Setiap pedagang antara Silverbrook dan pelabuhan menceritakan rumor yang sama tentang cahaya aneh yang muncul dari menara lonceng yang tenggelam setiap kali air pasang surut.
```

**System E**:
```text
Setiap pedagang antara Silverbrook dan pelabuhan menceritakan rumor yang sama tentang cahaya aneh yang muncul dari menara lonceng yang tenggelam setiap kali air pasang surut.
```

### [11/30] `bm_025` | Category: `layout_long_wrapping` | Bucket: `DIALOGUE` | Speaker: `Aldric`

**Source (`EN`)**:
```text
Even after months of copying ancient star charts inside the damp library basement, nobody could explain why three constellations vanished from the eastern horizon last winter.
```

**System A**:
```text
Bahkan setelah berbulan-bulan menyalin peta bintang kuno di dalam ruang bawah tanah perpustakaan yang lembap, tidak ada yang bisa menjelaskan mengapa tiga rasi bintang menghilang dari cakrawala timur musim dingin lalu.
```

**System B**:
```text
Bahkan setelah berbulan-bulan menyalin peta bintang kuno di ruang bawah tanah perpustakaan yang lembap, tidak ada yang bisa menjelaskan mengapa tiga rasi bintang menghilang dari ufuk timur musim dingin lalu.
```

**System C**:
```text
Bahkan setelah berbulan-bulan menyalin peta bintang kuno di ruang bawah tanah perpustakaan yang lembap, tidak ada yang bisa menjelaskan kenapa tiga rasi bintang menghilang dari ufuk timur musim dingin lalu.
```

**System D**:
```text
Even after months of copying ancient
```

**System E**:
```text
Bahkan setelah berbulan-bulan menyalin peta bintang kuno di ruang bawah tanah perpustakaan yang lembap, tidak ada yang bisa menjelaskan mengapa tiga rasi bintang menghilang dari ufuk timur musim dingin lalu.
```

### [12/30] `bm_026` | Category: `layout_long_wrapping` | Bucket: `DIALOGUE` | Speaker: `Rina`

**Source (`EN`)**:
```text
Remember to pack warm cloaks, dry rations, spare lantern oil, and healing herbs before meeting the caravan leader beside the western watchtower early tomorrow morning.
```

**System A**:
```text
Ingatlah untuk mengemas jubah hangat, ransum kering, minyak lentera cadangan, dan tanaman obat sebelum bertemu dengan pemimpin karavan di samping menara pengawal barat besok pagi.
```

**System B**:
```text
Remember to pack warm cloaks, dry rations,
```

**System C**:
```text
Ingatlah untuk mengemas jubah hangat, ransum kering, minyak lentera cadangan, dan tanaman obat sebelum bertemu dengan pemimpin karavan di samping menara pengawal barat besok pagi.
```

**System D**:
```text
Ingat untuk membawa jubah hangat, makanan kering, minyak lentera cadangan, dan ramuan penyembuh sebelum bertemu dengan pemimpin kafilah di samping menara pengawas barat pagi-pagi besok.
```

**System E**:
```text
Ingatlah untuk mengemas jubah hangat, ransum kering, minyak lentera cadangan, dan tanaman obat sebelum bertemu dengan pemimpin karavan di samping menara pengawal barat besok pagi.
```

### [13/30] `bm_037` | Category: `indonesian_possessives_casual` | Bucket: `DIALOGUE` | Speaker: `Lina`

**Source (`EN`)**:
```text
I must finish my study first, so that I can guide Alden tomorrow!
```

**System A**:
```text
Aku harus menyelesaikan studiku terlebih dahulu, agar aku bisa membimbing Alden besok!
```

**System B**:
```text
Aku harus menyelesaikan studiku dulu, agar aku bisa membimbing Alden besok!
```

**System C**:
```text
Aku harus menyelesaikan studiku dulu, agar aku bisa membimbing Alden besok!
```

**System D**:
```text
Aku harus menyelesaikan studiku dulu, agar aku bisa membimbing Alden besok!
```

**System E**:
```text
I must finish my study first, so that I can
```

### [14/30] `bm_038` | Category: `indonesian_possessives_casual` | Bucket: `DIALOGUE` | Speaker: `Lyra`

**Source (`EN`)**:
```text
Your question makes sense, wait inside my house first.
```

**System A**:
```text
Pertanyaanmu masuk akal, tunggu dulu di dalam rumahku.
```

**System B**:
```text
Pertanyaanmu masuk akal, tunggu di dalam rumahku dulu.
```

**System C**:
```text
Your question makes sense, wait inside my
```

**System D**:
```text
Pertanyaanmu masuk akal, tunggu di dalam rumahku dulu.
```

**System E**:
```text
Pertanyaanmu masuk akal, tunggu di dalam rumahku dulu.
```

### [15/30] `bm_039` | Category: `indonesian_possessives_casual` | Bucket: `DIALOGUE` | Speaker: `Rina`

**Source (`EN`)**:
```text
Don't forget your promise before leaving my room.
```

**System A**:
```text
Jangan lupa janjimu sebelum meninggalkan kamarku.
```

**System B**:
```text
Don't forget your promise before leaving my
```

**System C**:
```text
Jangan lupakan janjimu sebelum meninggalkan kamarku.
```

**System D**:
```text
Jangan lupakan janjimu sebelum meninggalkan kamarku.
```

**System E**:
```text
Jangan lupakan janjimu sebelum meninggalkan kamarku.
```

### [16/30] `bm_040` | Category: `indonesian_possessives_casual` | Bucket: `DIALOGUE` | Speaker: `Lyra`

**Source (`EN`)**:
```text
I dropped my bag near your shop earlier!
```

**System A**:
```text
Aku menjatuhkan tasku di dekat tokomu tadi!
```

**System B**:
```text
Aku menjatuhkan tasku di dekat tokomu tadi!
```

**System C**:
```text
Aku menjatuhkan tasku di dekat tokomu tadi!
```

**System D**:
```text
Aku menjatuhkan tasku di dekat tokomu tadi!
```

### [17/30] `bm_041` | Category: `indonesian_possessives_casual` | Bucket: `DIALOGUE` | Speaker: `Kael`

**Source (`EN`)**:
```text
My friend kept your secret safe inside this book.
```

**System A**:
```text
Temanku menyimpan rahasiamu dengan aman di dalam buku ini.
```

**System B**:
```text
Temanku menyimpan rahasiamu dengan aman di dalam buku ini.
```

**System C**:
```text
Temanku menjaga rahasiamu dengan aman di dalam buku ini.
```

**System D**:
```text
Temanku menyimpan rahasiamu dengan aman di dalam buku ini.
```

**System E**:
```text
My friend kept your secret safe inside this
```

### [18/30] `bm_042` | Category: `indonesian_possessives_casual` | Bucket: `DIALOGUE` | Speaker: `Raka`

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
Check your sword and wash your hands before
```

**System C**:
```text
Periksa pedangmu dan cuci tanganmu sebelum makan malam.
```

**System D**:
```text
Periksa pedangmu dan cuci tanganmu sebelum makan malam.
```

**System E**:
```text
Periksa pedangmu dan cuci tanganmu sebelum makan malam.
```

### [19/30] `bm_051` | Category: `loanword_tech_traps` | Bucket: `DIALOGUE` | Speaker: `Lyra`

**Source (`EN`)**:
```text
Take a quick selfie with your smartphone before sending that email!
```

**System A**:
```text
Take a quick selfie with your smartphone
```

**System B**:
```text
Ambil selfie cepat dengan ponsel cerdas Anda sebelum mengirim email itu!
```

**System C**:
```text
Ambil selfie cepat dengan HPmu sebelum mengirim email itu!
```

**System D**:
```text
Ambil selfie cepat dengan ponselmu sebelum mengirim email itu!
```

**System E**:
```text
Ambil selfie cepat dengan ponsel cerdas Anda sebelum mengirim email itu!
```

### [20/30] `bm_052` | Category: `loanword_tech_traps` | Bucket: `DIALOGUE` | Speaker: `Raka`

**Source (`EN`)**:
```text
The guild forum stays online all night, even when your account is offline.
```

**System A**:
```text
Forum guild tetap online sepanjang malam, bahkan ketika akun Anda sedang offline.
```

**System B**:
```text
The guild forum stays online all night, even
```

**System C**:
```text
Forum guild tetap online sepanjang malam, bahkan ketika akun Anda sedang offline.
```

**System D**:
```text
Forum guild tetap online sepanjang malam, bahkan ketika akun kamu sedang offline.
```

**System E**:
```text
Forum guild tetap online sepanjang malam, bahkan saat akunmu offline.
```

### [21/30] `bm_053` | Category: `loanword_tech_traps` | Bucket: `DIALOGUE` | Speaker: `Rina`

**Source (`EN`)**:
```text
Click the blue link with your mouse and type the passcode on the keyboard.
```

**System A**:
```text
Klik tautan biru dengan mouse kamu dan ketikkan kode sandi pada keyboard.
```

**System B**:
```text
Klik tautan biru dengan mouse Anda dan ketikkan kode sandi pada keyboard.
```

**System C**:
```text
Click the blue link with your mouse and type
```

**System D**:
```text
Klik tautan biru dengan mouse Anda dan ketikkan kode sandi pada keyboard.
```

**System E**:
```text
Klik tautan biru dengan mouse dan ketik kode sandi di keyboard.
```

### [22/30] `bm_054` | Category: `loanword_tech_traps` | Bucket: `DIALOGUE` | Speaker: `Kael`

**Source (`EN`)**:
```text
We found dusty 90s arcade flyers tucked inside the cardboard box.
```

**System A**:
```text
We found dusty 90s arcade flyers tucked
```

**System B**:
```text
Kami menemukan selebaran arcade tahun 90an yang berdebu terselip di dalam kotak kardus.
```

**System C**:
```text
Kami menemukan selebaran arcade tahun 90an yang berdebu terselip di dalam kotak kardus.
```

**System D**:
```text
Kami menemukan selebaran arcade tahun 90-an yang berdebu terselip di dalam kotak kardus.
```

**System E**:
```text
Kami menemukan selebaran arcade tahun 90an yang berdebu terselip di dalam kotak kardus.
```

### [23/30] `bm_055` | Category: `loanword_tech_traps` | Bucket: `DIALOGUE` | Speaker: `Lyra`

**Source (`EN`)**:
```text
Wait, oh my God, I forgot to mute my phone during briefing!
```

**System A**:
```text
Tunggu, ya Tuhan, saya lupa mematikan suara ponsel saya saat pengarahan!
```

**System B**:
```text
Tunggu, ya Tuhan, saya lupa mematikan suara ponsel saya saat pengarahan!
```

**System C**:
```text
Tunggu, ya ampun, aku lupa mematikan suara ponsel saat briefing!
```

**System D**:
```text
Tunggu, ya Tuhan, aku lupa mematikan suara ponselku saat pengarahan!
```

**System E**:
```text
Wait, oh my God, I forgot to mute my phone
```

### [24/30] `bm_061` | Category: `punctuation_emoji_parity` | Bucket: `DIALOGUE` | Speaker: `Lyra`

**Source (`EN`)**:
```text
Wait... did that statue just blink at me?
```

**System A**:
```text
Tunggu...apakah patung itu hanya berkedip ke arahku?
```

**System B**:
```text
Tunggu... apakah patung itu hanya berkedip ke arahku?
```

**System C**:
```text
Tunggu... apakah patung itu baru saja berkedip padaku?
```

**System D**:
```text
Tunggu...apakah patung itu hanya berkedip ke arahku?
```

### [25/30] `bm_062` | Category: `punctuation_emoji_parity` | Bucket: `DIALOGUE` | Speaker: `Aldric`

**Source (`EN`)**:
```text
Wait, why did the vault open by itself?!
```

**System A**:
```text
Tunggu, kenapa brankasnya terbuka sendiri?!
```

**System B**:
```text
Tunggu, kenapa brankasnya terbuka dengan sendirinya?!
```

**System C**:
```text
Tunggu, kenapa brankasnya terbuka dengan sendirinya?!
```

**System D**:
```text
Tunggu, kenapa brankasnya terbuka dengan sendirinya?!
```

### [26/30] `bm_063` | Category: `punctuation_emoji_parity` | Bucket: `DIALOGUE` | Speaker: `Rina`

**Source (`EN`)**:
```text
Great teamwork everyone :D!
```

**System A**:
```text
Kerja tim yang hebat semua :D!
```

**System B**:
```text
Kerja tim yang hebat semuanya :D!
```

**System C**:
```text
Kerja tim yang hebat semuanya :D!
```

**System D**:
```text
Kerja tim yang hebat semuanya :D!
```

### [27/30] `bm_064` | Category: `punctuation_emoji_parity` | Bucket: `DIALOGUE` | Speaker: `Alden`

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

**System C**:
```text
Temui pada pukul 10:30 tepat dengan 300 HP.
```

**System D**:
```text
Bertemu tepat pukul 10:30 dengan 300 HP.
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

**System C**:
```text
Permainan Baru
```

**System D**:
```text
Permainan Baru
```

### [29/30] `bm_072` | Category: `rpg_short_ui` | Bucket: `UI_MENU` | Speaker: `SYSTEM`

**Source (`EN`)**:
```text
Continue
```

**System A**:
```text
Lanjutkan
```

**System B**:
```text
Lanjutkan
```

**System C**:
```text
Lanjutkan
```

**System D**:
```text
Melanjutkan
```

### [30/30] `bm_073` | Category: `rpg_short_ui` | Bucket: `UI_MENU` | Speaker: `SYSTEM`

**Source (`EN`)**:
```text
Options
```

**System A**:
```text
Opsi
```

**System B**:
```text
Pilihan
```

**System C**:
```text
Opsi
```

**System D**:
```text
Pilihan
```
