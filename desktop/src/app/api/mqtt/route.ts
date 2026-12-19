import { NextResponse } from 'next/server';
import {
  connectMqtt,
  disconnectMqtt,
  getMqttMessages,
  getMqttStatus,
  publishMqtt,
  saveMqttConfig,
  subscribeMqtt,
  unsubscribeMqtt,
} from '@/lib/mqtt';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function GET(request: Request) {
  const { searchParams } = new URL(request.url);
  const action = searchParams.get('action') ?? 'status';
  try {
    if (action === 'messages') {
      const since = Number(searchParams.get('since') ?? 0);
      const limit = Number(searchParams.get('limit') ?? 200);
      return NextResponse.json(await getMqttMessages(since, limit));
    }
    return NextResponse.json(await getMqttStatus());
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}

export async function POST(request: Request) {
  try {
    const body = (await request.json()) as Record<string, unknown>;
    const action = typeof body.action === 'string' ? body.action : '';

    if (action === 'connect') {
      return NextResponse.json(
        await connectMqtt({
          host: typeof body.host === 'string' ? body.host : undefined,
          port: typeof body.port === 'number' ? body.port : undefined,
          username: typeof body.username === 'string' ? body.username : undefined,
          password: typeof body.password === 'string' ? body.password : undefined,
          client_id: typeof body.client_id === 'string' ? body.client_id : undefined,
          keepalive: typeof body.keepalive === 'number' ? body.keepalive : undefined,
          tls: typeof body.tls === 'boolean' ? body.tls : undefined,
        })
      );
    }
    if (action === 'disconnect') {
      return NextResponse.json(await disconnectMqtt());
    }
    if (action === 'save_config') {
      return NextResponse.json(
        await saveMqttConfig({
          host: typeof body.host === 'string' ? body.host : undefined,
          port: typeof body.port === 'number' ? body.port : undefined,
          username: typeof body.username === 'string' ? body.username : undefined,
          password: typeof body.password === 'string' ? body.password : undefined,
          client_id: typeof body.client_id === 'string' ? body.client_id : undefined,
          keepalive: typeof body.keepalive === 'number' ? body.keepalive : undefined,
          tls: typeof body.tls === 'boolean' ? body.tls : undefined,
        })
      );
    }
    if (action === 'subscribe') {
      const topic = typeof body.topic === 'string' ? body.topic.trim() : '';
      if (!topic) {
        return NextResponse.json({ error: '主题不能为空' }, { status: 400 });
      }
      return NextResponse.json(
        await subscribeMqtt(topic, typeof body.qos === 'number' ? body.qos : 0)
      );
    }
    if (action === 'unsubscribe') {
      const topic = typeof body.topic === 'string' ? body.topic.trim() : '';
      if (!topic) {
        return NextResponse.json({ error: '主题不能为空' }, { status: 400 });
      }
      return NextResponse.json(await unsubscribeMqtt(topic));
    }
    if (action === 'publish') {
      const topic = typeof body.topic === 'string' ? body.topic.trim() : '';
      if (!topic) {
        return NextResponse.json({ error: '主题不能为空' }, { status: 400 });
      }
      return NextResponse.json(
        await publishMqtt(
          topic,
          typeof body.payload === 'string' ? body.payload : '',
          typeof body.qos === 'number' ? body.qos : 0,
          body.retain === true
        )
      );
    }
    return NextResponse.json({ error: `未知操作: ${action}` }, { status: 400 });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}
