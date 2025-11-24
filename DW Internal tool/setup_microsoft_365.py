#!/usr/bin/env python
"""
Microsoft 365 Integration Setup Helper
This script helps you configure Microsoft 365 integration for the DWGC Hub.
"""

import os
import sys
import secrets

def print_header(text):
    print("\n" + "=" * 60)
    print(text)
    print("=" * 60 + "\n")

def print_step(num, text):
    print(f"\n[{num}] {text}")
    print("-" * 60)

def get_user_input(prompt, default=None, required=True):
    if default:
        prompt = f"{prompt} [{default}]: "
    else:
        prompt = f"{prompt}: "
    
    while True:
        value = input(prompt).strip()
        if value:
            return value
        elif default:
            return default
        elif not required:
            return ""
        else:
            print("This field is required. Please enter a value.")

def main():
    print_header("Microsoft 365 Integration Setup for DWGC Hub")
    
    print("This script will help you configure Microsoft 365 integration.")
    print("You'll need:")
    print("  1. Access to Azure Portal (portal.azure.com)")
    print("  2. Admin access to your Microsoft Business account")
    print("  3. Your hub server URL (e.g., http://10.0.0.48:5000)")
    print()
    
    proceed = input("Ready to start? (y/n): ").strip().lower()
    if proceed != 'y':
        print("Setup cancelled.")
        return
    
    print_step(1, "Azure AD App Registration")
    print("\nGo to: https://portal.azure.com")
    print("Navigate to: Azure Active Directory > App registrations > New registration")
    print("\nFill in:")
    print("  • Name: DW Growth & Capital Hub")
    print("  • Supported account types: Accounts in this organizational directory only")
    print("  • Redirect URI: Web - http://YOUR_SERVER:5000/auth/microsoft/callback")
    print("\nAfter registration, you'll get:")
    print("  • Application (client) ID")
    print("  • Directory (tenant) ID")
    
    input("\nPress Enter when you have completed the app registration...")
    
    client_id = get_user_input("Enter your Application (Client) ID")
    tenant_id = get_user_input("Enter your Directory (Tenant) ID", default="common")
    
    print_step(2, "Configure API Permissions")
    print("\nIn your app registration:")
    print("  1. Go to 'API permissions'")
    print("  2. Click 'Add a permission'")
    print("  3. Select 'Microsoft Graph' > 'Delegated permissions'")
    print("  4. Add these permissions:")
    print("     • User.Read")
    print("     • Calendars.Read")
    print("     • Calendars.ReadWrite")
    print("     • Mail.Read")
    print("     • Mail.ReadWrite")
    print("     • Mail.Send")
    print("     • Contacts.Read")
    print("     • Contacts.ReadWrite")
    print("     • Files.Read")
    print("     • Files.ReadWrite")
    print("     • Sites.Read.All")
    print("     • Sites.ReadWrite.All")
    print("     • Tasks.Read")
    print("     • Tasks.ReadWrite")
    print("     • Team.ReadBasic.All")
    print("     • Channel.ReadBasic.All")
    print("     • offline_access")
    print("  5. Click 'Add permissions'")
    print("  6. Click 'Grant admin consent for [Your Organization]'")
    
    input("\nPress Enter when you have granted admin consent...")
    
    print_step(3, "Create Client Secret")
    print("\nIn your app registration:")
    print("  1. Go to 'Certificates & secrets'")
    print("  2. Click 'New client secret'")
    print("  3. Description: 'DWGC Hub Production'")
    print("  4. Expires: 24 months (recommended)")
    print("  5. Click 'Add'")
    print("  6. IMPORTANT: Copy the 'Value' immediately (you won't see it again!)")
    
    client_secret = get_user_input("Enter your Client Secret Value")
    
    print_step(4, "Configure Redirect URI")
    server_url = get_user_input(
        "Enter your hub server URL (e.g., http://10.0.0.48:5000)",
        default="http://10.0.0.48:5000"
    )
    redirect_uri = f"{server_url}/auth/microsoft/callback"
    
    print(f"\nYour redirect URI should be: {redirect_uri}")
    print("Make sure this EXACT URL is added in Azure AD > App registration > Authentication > Redirect URIs")
    
    input("\nPress Enter when you have added the redirect URI...")
    
    print_step(5, "Generate Configuration")
    
    # Generate a secure secret key
    hub_secret = secrets.token_urlsafe(32)
    
    print("\n" + "=" * 60)
    print("CONFIGURATION VALUES")
    print("=" * 60)
    print("\nAdd these to your environment variables:\n")
    print(f"MS_CLIENT_ID={client_id}")
    print(f"MS_CLIENT_SECRET={client_secret}")
    print(f"MS_TENANT={tenant_id}")
    print(f"MS_REDIRECT_URI={redirect_uri}")
    print(f"DWGC_HUB_SECRET={hub_secret}")
    
    print("\n" + "=" * 60)
    print("WINDOWS POWERSHELL COMMANDS")
    print("=" * 60)
    print("\nRun these commands in PowerShell:\n")
    print(f'$env:MS_CLIENT_ID="{client_id}"')
    print(f'$env:MS_CLIENT_SECRET="{client_secret}"')
    print(f'$env:MS_TENANT="{tenant_id}"')
    print(f'$env:MS_REDIRECT_URI="{redirect_uri}"')
    print(f'$env:DWGC_HUB_SECRET="{hub_secret}"')
    
    print("\n" + "=" * 60)
    print("PERMANENT ENVIRONMENT VARIABLES (Windows)")
    print("=" * 60)
    print("\nTo make these permanent, use System Properties:")
    print("  1. Right-click 'This PC' > Properties")
    print("  2. Advanced system settings > Environment Variables")
    print("  3. Add new User/System variables with the values above")
    print("\nOR use PowerShell (as Administrator):")
    print(f'[System.Environment]::SetEnvironmentVariable("MS_CLIENT_ID", "{client_id}", "User")')
    print(f'[System.Environment]::SetEnvironmentVariable("MS_CLIENT_SECRET", "{client_secret}", "User")')
    print(f'[System.Environment]::SetEnvironmentVariable("MS_TENANT", "{tenant_id}", "User")')
    print(f'[System.Environment]::SetEnvironmentVariable("MS_REDIRECT_URI", "{redirect_uri}", "User")')
    print(f'[System.Environment]::SetEnvironmentVariable("DWGC_HUB_SECRET", "{hub_secret}", "User")')
    
    # Save to .env file
    env_file = ".env"
    print("\n" + "=" * 60)
    print("SAVING TO .env FILE")
    print("=" * 60)
    
    env_content = f"""# Microsoft 365 Integration Configuration
# Generated by setup_microsoft_365.py
# DO NOT COMMIT THIS FILE TO VERSION CONTROL

MS_CLIENT_ID={client_id}
MS_CLIENT_SECRET={client_secret}
MS_TENANT={tenant_id}
MS_REDIRECT_URI={redirect_uri}
DWGC_HUB_SECRET={hub_secret}
"""
    
    try:
        with open(env_file, 'w') as f:
            f.write(env_content)
        print(f"\n✓ Configuration saved to {env_file}")
        print("  Note: Make sure .env is in your .gitignore file!")
    except Exception as e:
        print(f"\n⚠ Could not save to .env file: {e}")
        print("  Please save the configuration manually.")
    
    print_step(6, "Install Dependencies")
    print("\nInstall required Python packages:")
    print("  pip install msal requests python-dotenv")
    
    print_step(7, "Test the Integration")
    print("\n1. Make sure environment variables are set")
    print("2. Restart your Flask application")
    print("3. Go to your hub login page")
    print("4. Click 'Sign in with Microsoft 365'")
    print("5. Complete the authentication flow")
    print("6. You should be redirected back to the hub")
    
    print("\n" + "=" * 60)
    print("SETUP COMPLETE!")
    print("=" * 60)
    print("\nNext steps:")
    print("  1. Install dependencies: pip install msal requests python-dotenv")
    print("  2. Set environment variables (see above)")
    print("  3. Restart the Flask application")
    print("  4. Test the Microsoft 365 login")
    print("\nIf you encounter issues, check MICROSOFT_365_SETUP.md for troubleshooting.")

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n\nSetup cancelled by user.")
        sys.exit(0)
    except Exception as e:
        print(f"\n\nError: {e}")
        sys.exit(1)

