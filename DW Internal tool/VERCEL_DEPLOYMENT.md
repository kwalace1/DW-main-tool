# Deploying DWGC Hub to Vercel

## Overview
This guide will help you deploy the DW Growth & Capital Hub to Vercel, similar to how Katana is deployed at https://zenith-iota.vercel.app/

## Prerequisites
1. Vercel account (sign up at https://vercel.com)
2. Git repository (GitHub, GitLab, or Bitbucket)
3. Your code pushed to the repository

## Important Notes

### Database Considerations
⚠️ **SQLite databases won't work on Vercel** because:
- Vercel uses serverless functions (ephemeral storage)
- SQLite files are local and won't persist
- Each function invocation is stateless

**Solutions:**
1. **Use a cloud database** (recommended):
   - PostgreSQL (Vercel Postgres, Supabase, Neon)
   - MySQL (PlanetScale, Railway)
   - MongoDB Atlas

2. **Keep SQLite for local dev, migrate for production**

### File Storage
- Uploads folder won't persist on Vercel
- Use cloud storage: Vercel Blob, AWS S3, or Cloudinary

## Deployment Steps

### 1. Prepare Your Repository

Make sure your code is in a Git repository:
```bash
git init
git add .
git commit -m "Initial commit"
git remote add origin your-repo-url
git push -u origin main
```

### 2. Install Vercel CLI

```bash
npm install -g vercel
```

Or use npx:
```bash
npx vercel
```

### 3. Configure Environment Variables

Before deploying, set these in Vercel dashboard:

**Required:**
- `DWGC_HUB_SECRET` - Random secret key for sessions
- `MS_CLIENT_ID` - Microsoft 365 app client ID
- `MS_CLIENT_SECRET` - Microsoft 365 app client secret
- `MS_TENANT` - Your Microsoft tenant ID
- `MS_REDIRECT_URI` - Your Vercel URL + `/auth/microsoft/callback`

**Optional:**
- `FLASK_ENV=production`
- `FLASK_DEBUG=false`

### 4. Update Redirect URI

In Azure AD, update your redirect URI to:
```
https://your-app-name.vercel.app/auth/microsoft/callback
```

### 5. Deploy to Vercel

**Option A: Using Vercel Dashboard**
1. Go to https://vercel.com/new
2. Import your Git repository
3. Vercel will auto-detect Python
4. Add environment variables
5. Click Deploy

**Option B: Using Vercel CLI**
```bash
vercel login
vercel
```

Follow the prompts:
- Set up and deploy? **Yes**
- Which scope? **Your account**
- Link to existing project? **No**
- Project name? **dwgc-hub** (or your choice)
- Directory? **./** (current directory)
- Override settings? **No**

### 6. Production Deployment

```bash
vercel --prod
```

## Configuration Files

### vercel.json
Already created - configures Python runtime and routes

### api/index.py
Serverless function wrapper for Flask app

### requirements.txt
Python dependencies for Vercel

## Post-Deployment

### 1. Update Microsoft 365 Redirect URI
Update in Azure AD to match your Vercel URL:
```
https://your-app.vercel.app/auth/microsoft/callback
```

### 2. Update Katana Link
If you want to update the Katana link in the hub, edit `Tool.py`:
```python
DWGC_TOOL_URLS = {
    "katana": "https://zenith-iota.vercel.app/",
    # ... other tools
}
```

### 3. Database Migration
If using SQLite locally, you'll need to:
1. Export your data
2. Set up a cloud database
3. Update database connection strings
4. Import your data

## Troubleshooting

### "Module not found" errors
- Check `requirements.txt` includes all dependencies
- Vercel installs from requirements.txt automatically

### "Database locked" or SQLite errors
- SQLite doesn't work on Vercel
- Migrate to a cloud database (PostgreSQL recommended)

### "Redirect URI mismatch"
- Update redirect URI in Azure AD to match Vercel URL
- Format: `https://your-app.vercel.app/auth/microsoft/callback`

### Environment variables not loading
- Check Vercel dashboard > Settings > Environment Variables
- Redeploy after adding variables
- Use `.env` file for local development only

## Custom Domain

1. Go to Vercel dashboard > Your Project > Settings > Domains
2. Add your custom domain
3. Update DNS records as instructed
4. Update redirect URI in Azure AD to match custom domain

## Continuous Deployment

Vercel automatically deploys on:
- Push to main branch (production)
- Push to other branches (preview deployments)

## Local Development

For local development, continue using:
```bash
python Tool.py
```

The Vercel setup is only for production deployment.

## Next Steps

1. Deploy to Vercel
2. Update Microsoft 365 redirect URI
3. Test authentication flow
4. Set up cloud database (if needed)
5. Configure custom domain (optional)

