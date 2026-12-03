import { createRoot } from 'react-dom/client';
import { MiniApp } from './miniApp';
import './styles.css';
import './mini.css';

createRoot(document.getElementById('root')!).render(<MiniApp />);
