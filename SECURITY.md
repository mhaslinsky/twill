# Security Policy

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| 1.x.x   | :white_check_mark: |

## Reporting a Vulnerability

We take security vulnerabilities seriously. If you discover a security issue, please report it responsibly.

### How to Report

Do not disclose a vulnerability in public. A private reporting contact has not been configured.

### What to Include

- Description of the vulnerability
- Steps to reproduce
- Potential impact
- Suggested fix (if any)

## Security Best Practices

When self-hosting Twill, follow these recommendations:

### Secrets Management

- Generate strong secrets: `openssl rand -hex 32`
- Never commit `.env` files
- Rotate secrets periodically
- Use different secrets for each environment

### Network Security

- Always use HTTPS in production
- Place behind a reverse proxy (nginx, Caddy, Traefik)
- Use firewall rules to limit exposure
- Consider VPN for admin access

### Authentication

- Use OIDC provider for multi-user deployments
- Enable MFA on your OIDC provider
- Regularly review user access

### Updates

- Keep Docker images updated
- Monitor Dependabot alerts
- Subscribe to security advisories

### Backups

- Regular database backups
- Store backups securely (encrypted)
- Test backup restoration

## Known Security Considerations

### Image Storage

- Uploaded images are stored on disk
- Access controlled via user authentication
- Consider disk encryption for sensitive deployments

### AI Service

- AI requests may contain clothing images
- Use local AI (Ollama) for maximum privacy
- Review AI provider privacy policies if using cloud services

### Database

- Passwords are not stored (OIDC-based auth)
- Session tokens use secure JWT
- Database should be on private network

## Acknowledgments

We appreciate security researchers who help keep Twill secure. Contributors will be acknowledged (with permission) in release notes.
