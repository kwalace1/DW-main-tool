# Microsoft 365 Integration Setup Guide

## Overview
The DW Growth & Capital Hub now supports Microsoft 365 Single Sign-On (SSO) authentication, allowing users to sign in with their Microsoft 365 accounts.

## Features Added
1. **Microsoft 365 SSO Authentication** - Users can sign in with their Microsoft 365 accounts
2. **Enhanced User Profile** - Shows Microsoft profile information in the hub
3. **Improved Dashboard** - Better user experience with Microsoft integration
4. **Fallback Authentication** - Still supports email/password for demo/testing

## Setup Instructions

### 1. Register Application in Azure AD

1. Go to [Azure Portal](https://portal.azure.com)
2. Navigate to **Azure Active Directory** > **App registrations**
3. Click **New registration**
4. Fill in:
   - **Name**: DW Growth & Capital Hub
   - **Supported account types**: Accounts in this organizational directory only (Single tenant)
   - **Redirect URI**: 
     - Type: Web
     - URI: `http://10.0.0.48:5000/auth/microsoft/callback`
5. Click **Register**

### 2. Configure API Permissions

1. In your app registration, go to **API permissions**
2. Click **Add a permission**
3. Select **Microsoft Graph** > **Delegated permissions**
4. Add the following permissions (all available in Microsoft Business Basic):
   - `User.Read` - Sign in and read user profile
   - `Calendars.Read` - Read user calendars
   - `Calendars.ReadWrite` - Read and write calendars
   - `Mail.Read` - Read user mail
   - `Mail.ReadWrite` - Read and write mail
   - `Mail.Send` - Send mail
   - `Contacts.Read` - Read contacts
   - `Contacts.ReadWrite` - Read and write contacts
   - `Files.Read` - Read OneDrive files
   - `Files.ReadWrite` - Read and write OneDrive files
   - `Sites.Read.All` - Read SharePoint sites
   - `Sites.ReadWrite.All` - Read and write SharePoint
   - `Tasks.Read` - Read tasks (Microsoft To-Do)
   - `Tasks.ReadWrite` - Read and write tasks
   - `Team.ReadBasic.All` - Read Teams information
   - `Channel.ReadBasic.All` - Read Teams channels
   - `offline_access` - Maintain access to data (REQUIRED for refresh tokens)
5. Click **Add permissions**
6. **IMPORTANT:** Click **Grant admin consent for [Your Organization]**
   - This step is required for the permissions to work
   - Only admins can grant consent

### 3. Create Client Secret

1. In your app registration, go to **Certificates & secrets**
2. Click **New client secret**
3. Add a description (e.g., "Hub Production Secret")
4. Set expiration (recommend 24 months)
5. Click **Add**
6. **Copy the secret value immediately** (you won't be able to see it again)

### 4. Get Application (Client) ID

1. In your app registration, go to **Overview**
2. Copy the **Application (client) ID**
3. Copy the **Directory (tenant) ID** (optional, use "common" for multi-tenant)

### 5. Set Environment Variables

**Option A: Use .env file (Recommended)**
Create a `.env` file in your project root:
```env
MS_CLIENT_ID=your-application-client-id
MS_CLIENT_SECRET=your-client-secret-value
MS_TENANT=your-tenant-id
MS_REDIRECT_URI=http://10.0.0.48:5000/auth/microsoft/callback
DWGC_HUB_SECRET=your-secure-random-secret-key
```

Then install python-dotenv:
```bash
pip install python-dotenv
```

**Option B: Windows PowerShell (Temporary - Session Only)**
```powershell
$env:MS_CLIENT_ID="your-client-id"
$env:MS_CLIENT_SECRET="your-client-secret"
$env:MS_TENANT="your-tenant-id"
$env:MS_REDIRECT_URI="http://10.0.0.48:5000/auth/microsoft/callback"
$env:DWGC_HUB_SECRET="your-secret-key"
```

**Option C: Windows System Environment Variables (Permanent)**
1. Right-click "This PC" > Properties
2. Advanced system settings > Environment Variables
3. Add new User variables with the values above

**Option D: PowerShell (Permanent - Run as Administrator)**
```powershell
[System.Environment]::SetEnvironmentVariable("MS_CLIENT_ID", "your-client-id", "User")
[System.Environment]::SetEnvironmentVariable("MS_CLIENT_SECRET", "your-client-secret", "User")
[System.Environment]::SetEnvironmentVariable("MS_TENANT", "your-tenant-id", "User")
[System.Environment]::SetEnvironmentVariable("MS_REDIRECT_URI", "http://10.0.0.48:5000/auth/microsoft/callback", "User")
[System.Environment]::SetEnvironmentVariable("DWGC_HUB_SECRET", "your-secret-key", "User")
```

### 6. Install Dependencies

```bash
pip install msal requests python-dotenv
```

The `python-dotenv` package allows loading environment variables from a `.env` file automatically.

## Testing

1. Start the server: `python Tool.py`
2. Navigate to: `http://10.0.0.48:5000`
3. You should see a "Sign in with Microsoft 365" button
4. Click it and complete the Microsoft authentication flow
5. You should be redirected back to the hub dashboard

## Fallback Authentication

If Microsoft 365 is not configured, the hub will fall back to email/password authentication using:
- Email: Set via `DWGC_DEMO_EMAIL` environment variable
- Password: Set via `DWGC_DEMO_PASSWORD` environment variable

## Troubleshooting

### "Microsoft 365 authentication is not configured"
- Check that `MS_CLIENT_ID` and `MS_CLIENT_SECRET` are set
- Verify the environment variables are loaded

### "Authentication failed"
- Verify the redirect URI matches exactly in Azure AD
- Check that API permissions are granted and admin consent is provided
- Ensure the client secret hasn't expired

### "Could not retrieve user information"
- Verify the `User.Read` permission is granted
- Check that the access token is valid

## Security Notes

- Never commit client secrets to version control
- Use environment variables or secure secret management
- Rotate client secrets regularly
- Use HTTPS in production (update redirect URI accordingly)
- Set appropriate token expiration times

## Next Steps

1. Configure Microsoft 365 authentication
2. Test the SSO flow
3. Customize the dashboard further
4. Add calendar/email integration features
5. Set up role-based access control


