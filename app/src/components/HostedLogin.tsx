import { useState } from 'react';
import { reconnectCore, run } from '../data';
import { android, chooseServer, hostedUrl, signIn } from '../native';

export function HostedLogin({ error }: { error: string | null }) {
  const [problem, setProblem] = useState('');
  return <main className="phone-login">
    <div className="brand">badshop<span>✱</span></div>
    <h1>Connect to your workspace</h1>
    <p>Use a private BadShop server you trust. Photos you import here, edits and projects are processed there.</p>
    <form onSubmit={event => {
      event.preventDefault();
      const fields = new FormData(event.currentTarget);
      try {
        signIn(String(fields.get('server') ?? ''), String(fields.get('token')));
        event.currentTarget.reset();
        run(reconnectCore);
      } catch (reason) {
        setProblem(reason instanceof Error ? reason.message : 'Check the server address.');
      }
    }}>
      {chooseServer ? <label>Server address<input name="server" required type="url" autoCapitalize="none"
        placeholder="https://core.example.org" autoComplete="off" /></label> : <code>{hostedUrl}</code>}
      <label>Server token<input required type="password" name="token" autoComplete="off" /></label>
      <p>The token is kept only for this tab. Never put it in a public link.</p>
      {(problem || error) && <p role="alert">{problem || error}</p>}
      <button className="primary">Connect</button>
    </form>
    {android && <a href="/offline/phone.html">Back to on-device edits</a>}
  </main>;
}
