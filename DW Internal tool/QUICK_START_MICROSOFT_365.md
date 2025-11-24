# Quick Start: Microsoft 365 Integration

## Step-by-Step Setup for Microsoft Business Basic

### Prerequisites
- Microsoft Business Basic subscription
- Admin access to Azure Portal
- Python packages: `msal`, `requests`, `python-dotenv` (already installed ✓)

### Quick Setup (5 minutes)

#### 1. Run the Setup Script
```bash
python setup_microsoft_365.py
```

This interactive script will:
- Guide you through Azure AD app registration
- Help you configure API permissions
- Generate your configuration values
- Create a `.env` file automatically

#### 2. Manual Setup (Alternative)

**A. Register App in Azure AD**
1. Go to https://portal.azure.com
2. Azure Active Directory > App registrations > New registration
3. Name: `DW Growth & Capital Hub`
4. Account types: **Single tenant** (your organization only)
5. Redirect URI: `Web` → `http://YOUR_IP:5000/auth/microsoft/callback`
6. Click **Register**

**B. Get Your IDs**
- Copy **Application (client) ID** from Overview
- Copy **Directory (tenant) ID** from Overview

**C. Create Client Secret**
1. Go to **Certificates & secrets**
2. **New client secret**
3. Description: `DWGC Hub`
4. Expires: **24 months**
5. Click **Add** and **COPY THE VALUE** (you won't see it again!)

**D. Configure API Permissions**
1. Go to **API permissions**
2. **Add a permission** → **Microsoft Graph** → **Delegated permissions**
3. Add these permissions:
   ```
   User.Read
   Calendars.Read
   Calendars.ReadWrite
   Mail.Read
   Mail.ReadWrite
   Mail.Send
   Contacts.Read
   Contacts.ReadWrite
   Files.Read
   Files.ReadWrite
   Sites.Read.All
   Sites.ReadWrite.All
   Tasks.Read
   Tasks.ReadWrite
   Team.ReadBasic.All
   Channel.ReadBasic.All
   offline_access
   ```
4. Click **Add permissions**
5. **IMPORTANT:** Click **Grant admin consent for [Your Organization]**

**E. Set Environment Variables**

Create a `.env` file in your project root:
```env
MS_CLIENT_ID=your-client-id-here
MS_CLIENT_SECRET=your-client-secret-here
MS_TENANT=your-tenant-id-here
MS_REDIRECT_URI=http://10.0.0.48:5000/auth/microsoft/callback
DWGC_HUB_SECRET=generate-a-random-secret-key
```

Or set in PowerShell (temporary):
```powershell
$env:MS_CLIENT_ID="your-client-id"
$env:MS_CLIENT_SECRET="your-client-secret"
$env:MS_TENANT="your-tenant-id"
$env:MS_REDIRECT_URI="http://10.0.0.48:5000/auth/microsoft/callback"
$env:DWGC_HUB_SECRET="your-secret-key"
```

### 3. Test the Integration

1. Restart your Flask app: `python Tool.py`
2. Go to the login page
3. Click **"Sign in with Microsoft 365"**
4. Sign in with your Microsoft Business account
5. Grant permissions when prompted
6. You should be redirected back to the hub

### Troubleshooting

**"Microsoft 365 authentication is not configured"**
- Check that `.env` file exists and has correct values
- Or verify environment variables are set
- Restart the Flask app after setting variables

**"Authentication failed"**
- Verify redirect URI matches exactly in Azure AD
- Check that admin consent was granted
- Ensure client secret hasn't expired

**"Could not retrieve user information"**
- Verify `User.Read` permission is granted
- Check admin consent was provided

### What You Get

Once configured, you'll have access to:
- ✅ Outlook email integration
- ✅ Calendar events
- ✅ OneDrive files
- ✅ SharePoint sites
- ✅ Contacts
- ✅ Microsoft To-Do tasks
- ✅ Teams information

All accessible directly from the hub dashboard!

