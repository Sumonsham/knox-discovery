# Knox TV — Cloud Discovery (GitHub Actions)

এই repo আপনার phone বা PC ছাড়াই প্রতি ২ ঘণ্টায় GitHub-এ IPTV repo খোঁজে, যাচাই করে, আর ফলাফল আপনার Firebase-এ লেখে।
Knox TV app-এর **Admin → GitHub Discovery** tab-এ সব দেখা যাবে, সঙ্গে সবুজ লেখা "Running in the cloud"।
Public repo-তে GitHub Actions **সম্পূর্ণ free**।

App-এর ভেতরের discovery-র নিয়মই এখানে মানা হয়:
- Paid channel নেই এমন repo নিজে থেকে চালু হয়।
- Paid channel আছে এমন repo **Review**-তে অপেক্ষা করে।
- Paid-TV channel সবসময় বাদ যায়।

## ১. Firebase-এর service account key নিন (একবারই)
1. https://console.firebase.google.com খুলে আপনার **knox-tv** project-এ যান।
2. বাঁ দিকের উপরের ⚙️ (gear) → **Project settings** → **Service accounts** tab।
3. **Generate new private key** চাপুন, তারপর **Generate key** চাপুন। একটা `.json` ফাইল নামবে।
4. ⚠️ এই ফাইলটা **কখনো GitHub-এ upload করবেন না**। এটা আপনার পুরো database-এর চাবি।

## ২. GitHub repo বানান
1. https://github.com-এ login করুন, তারপর **New repository** চাপুন।
2. নাম দিন `knox-discovery`, **Public** রাখুন, তারপর **Create repository** চাপুন।
3. **uploading an existing file** চাপুন। এই zip-এর ভেতরের সব ফাইল আর folder টেনে এনে ছেড়ে দিন:
   `.github`, `discovery`, `requirements.txt`, `README.md`, `.gitignore`।
   তারপর **Commit changes** চাপুন।
   - `.github` folder দেখা না গেলে: Windows File Explorer-এ **View → Show → Hidden items** চালু করুন।

## ৩. Key-টা GitHub Secret-এ রাখুন
1. Repo-র **Settings** → **Secrets and variables** → **Actions** → **New repository secret**।
2. **Name**: `FIREBASE_SERVICE_ACCOUNT`
3. **Secret**: ধাপ ১-এ নামানো `.json` ফাইলটা Notepad-এ খুলে **পুরো লেখা** copy করে এখানে paste করুন।
4. **Add secret** চাপুন। Secret কেউ দেখতে পায় না, এমনকি repo public হলেও না।

## ৩খ. Short Drama-র জন্য YouTube key (ঐচ্ছিক, কিন্তু Short Drama চাইলে লাগবে)
1. https://console.cloud.google.com খুলুন, উপরে আপনার Firebase project (knox-tv) বেছে নিন।
2. **APIs & Services → Library** → "YouTube Data API v3" খুঁজে **Enable** চাপুন।
3. **APIs & Services → Credentials → Create credentials → API key** চাপুন, তৈরি হওয়া key copy করুন।
4. GitHub repo → Settings → Secrets → Actions → New secret:
   Name `YOUTUBE_API_KEY`, Secret-এ key-টা paste করুন।
5. App-এর Movies অংশের জন্য: Admin → Settings → **YouTube API key** ঘরেও key দিন। ওখানে দেওয়ার জন্য আলাদা
   একটা key বানিয়ে Google Cloud-এ "Android apps" দিয়ে সীমিত (restrict) করে রাখা নিরাপদ।

Short drama নিজে থেকে খোঁজা হয় শুধু বৈধ YouTube Data API দিয়ে। ReelShort, DramaBox, ShortMax, FlexTV, Kuku TV-র
কোনো বৈধ public API নেই, তাই ওদের থেকে নেওয়া হয় না।

## ৪. চালু করুন
1. Repo-র **Actions** tab খুলুন। জিজ্ঞেস করলে **I understand my workflows, go ahead and enable them** চাপুন।
2. বাঁ দিকে **Knox TV discovery** → **Run workflow** → job হিসেবে `all` বেছে → **Run workflow** চাপুন।
3. ৫–২০ মিনিট পরে সবুজ টিক দেখাবে। তারপর app-এর Admin → GitHub Discovery tab-এ repo-গুলো দেখা যাবে।

এরপর থেকে প্রতি ২ ঘণ্টায় নিজে থেকে চলবে।
কোন কাজ কত ঘণ্টা পরপর হবে, সেটা app-এর **Schedules & token** থেকে ঠিক করুন। Cloud runner সেই সেটিংসই মানে।

## জেনে রাখুন
- Cloud runner চালু থাকলে phone নিজে থেকে আর discovery চালায় না, তাই একই কাজ দুবার হয় না।
  App থেকে হাতে বোতাম চাপলে তখনও phone-এ চলে।
- GitHub-এর নিয়ম: public repo-তে ৬০ দিন কোনো পরিবর্তন না হলে scheduled কাজ থেমে যায়।
  এখানে workflow নিজেই ৩০ দিনে একবার একটা ছোট পরিবর্তন করে রাখে, যাতে না থামে।
- প্রতিটা run-এর ফলাফল Actions tab-এ আর Firebase-এর `sync_history`-তে থাকে।

## অচল channel (নিজে থেকে)
প্রতিবার চলার সময় এটা সব ফোন / TV-র "কোন channel চলছে না" রিপোর্টও (Firebase-এর `health`) যোগ করে:
৮০% ফোনে (কমপক্ষে ৩টা) না চললে channel সবার জন্য লুকায়, ৫০%-এর নিচে নামলে ফিরে আসে,
আর দিনে একবার ওই channel-গুলোর নতুন লিংক GitHub-এ খোঁজে (নতুন repo Review-তে যায়, approve আপনি করবেন)।
