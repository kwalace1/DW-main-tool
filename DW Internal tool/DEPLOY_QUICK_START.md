# Quick Start: Deploy to Vercel

## 🚀 Fast Deployment Steps

### 1. Push to GitHub/GitLab/Bitbucket
```bash
git init
git add .
git commit -m "Ready for Vercel deployment"
git remote add origin YOUR_REPO_URL
git push -u origin main
```

### 2. Deploy on Vercel

**Option A: Via Dashboard (Easiest)**
1. Go to https://vercel.com/new
2. Click "Import Git Repository"
3. Select your repository
4. Vercel will auto-detect Python
5. Add environment variables (see below)
6. Click "Deploy"

**Option B: Via CLI**
```bash
npm install -g vercel
vercel login
vercel
```

### 3. Set Environment Variables

In Vercel Dashboard → Your Project → Settings → Environment Variables, add:

```
DWGC_HUB_SECRET=your-random-secret-key-here
MS_CLIENT_ID=your-azure-app-client-id
MS_CLIENT_SECRET=your-azure-app-client-secret
MS_TENANT=your-tenant-id-or-common
MS_REDIRECT_URI=https://your-app.vercel.app/auth/microsoft/callback
FLASK_ENV=production
```

### 4. Update Azure AD Redirect URI

After deployment, update your Azure AD app:
1. Go to Azure Portal → App Registrations → Your App
2. Authentication → Redirect URIs
3. Add: `https://your-app.vercel.app/auth/microsoft/callback`

### 5. Deploy!

Click "Deploy" and wait ~2 minutes. Your app will be live at:
```
https://your-app.vercel.app
```

## ⚠️ Important Notes

### Database Migration Required
SQLite won't work on Vercel. You'll need to:
1. Set up a cloud database (PostgreSQL recommended)
2. Update database connection in `Tool.py`
3. Migrate your data

**Quick Database Options:**
- **Vercel Postgres** (easiest, built-in)
- **Supabase** (free tier available)
- **Neon** (serverless PostgreSQL)

### File Uploads
The `uploads/` folder won't persist. Use:
- **Vercel Blob Storage**
- **AWS S3**
- **Cloudinary**

## 🎯 After Deployment

1. Test login at: `https://your-app.vercel.app/login`
2. Test Microsoft 365 connection
3. Update any hardcoded URLs in your code
4. Set up custom domain (optional)

## 📚 Full Documentation

See `VERCEL_DEPLOYMENT.md` for detailed instructions.

