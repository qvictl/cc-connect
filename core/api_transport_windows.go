package core

import (
	"fmt"

	"github.com/chenhg5/cc-connect/internal/localapi"
)

func listenLocalAPIWithOptions(dataDir string, opts APISocketOptions) (apiEndpoint, error) {
	if opts.Group != "" {
		return apiEndpoint{}, fmt.Errorf("api socket group is not supported on Windows")
	}
	if _, err := apiSocketMode(opts); err != nil {
		return apiEndpoint{}, err
	}
	listener, err := localapi.Listen(dataDir)
	if err != nil {
		return apiEndpoint{}, err
	}
	return apiEndpoint{path: listener.EndpointPath(), listener: listener}, nil
}
