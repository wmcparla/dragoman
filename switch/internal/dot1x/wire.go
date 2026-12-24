package dot1x

import (
	"fmt"
	"sync"
)

// Sockets is the real Wire: one packet socket per controlled port for EAPOL, and one for the other frames where they matter.
type Sockets struct {
	mu    sync.Mutex
	ports map[string]*sockets
}

type sockets struct{ eap, host *listener }

const hostFrame = 64 // bytes of a frame that is not EAPOL: its sender is all that is read

// Watch implements Wire.
func (w *Sockets) Watch(netdev string, others []mac, all bool, f func([]byte, bool)) error {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.ports == nil {
		w.ports = map[string]*sockets{}
	}
	p := w.ports[netdev]
	if p == nil {
		l, err := listen(netdev, eapolFilter(), 14+4+eapMax+64, func(b []byte) { f(b, true) })
		if err != nil {
			return err
		}
		p = &sockets{eap: l}
		w.ports[netdev] = p
	}
	switch {
	case !all && p.host != nil:
		p.host.close()
		p.host = nil
	case all && p.host != nil:
		return p.host.setFilter(hostFilter(others))
	case all:
		l, err := listen(netdev, hostFilter(others), hostFrame, func(b []byte) { f(b, false) })
		if err != nil {
			return err
		}
		p.host = l
	}
	return nil
}

// Unwatch implements Wire.
func (w *Sockets) Unwatch(netdev string) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if p := w.ports[netdev]; p != nil {
		p.eap.close()
		if p.host != nil {
			p.host.close()
		}
		delete(w.ports, netdev)
	}
}

// Send implements Wire.
func (w *Sockets) Send(netdev string, b []byte) error {
	w.mu.Lock()
	defer w.mu.Unlock()
	if p := w.ports[netdev]; p != nil {
		return p.eap.send(netdev, b)
	}
	return fmt.Errorf("not listening")
}
